"""
The deploy to Azure Container Apps: .github/workflows/deploy-azure.yml. It can
change the Azure resources and runs the migrations on the live database, so
these tests pin what keeps it safe: when it runs, that it waits for CI to pass
on its commit, what its token may do, where the credentials go, that a failed
push is retried but still fails in the end, that the migrations finish before
the app moves, and that only the exact healthy body counts as a deploy that
worked.

No database and no Azure needed: they read the workflow and the Dockerfile,
and run the workflow's wait and push scripts with fake gh, docker and sleep
commands (those tests need bash, so they skip where there is none).
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-azure.yml"


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def job(workflow) -> dict:
    return workflow["jobs"]["deploy"]


@pytest.fixture(scope="module")
def wait_job(workflow) -> dict:
    return workflow["jobs"]["wait-for-ci"]


def _runs(job: dict) -> list[str]:
    return [step.get("run", "") for step in job["steps"]]


def _step(job: dict, name: str) -> dict:
    (step,) = [step for step in job["steps"] if step.get("name") == name]
    return step


def _index(job: dict, fragment: str) -> int:
    (index,) = [i for i, run in enumerate(_runs(job)) if fragment in run]
    return index


def _image_sources() -> set[str]:
    """What the Dockerfile COPYs, as push paths: a directory as `dir/**`."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    sources = set()
    for line in re.findall(r"^COPY (.+)$", dockerfile, re.MULTILINE):
        *copied, _destination = line.split()
        assert not any(part.startswith("--") for part in copied), line
        sources |= {f"{s.rstrip('/')}/**" if s.endswith("/") else s for s in copied}
    return sources


def test_a_merge_that_changes_the_image_deploys_and_nothing_else_does(workflow):
    # YAML 1.1 reads a bare `on` key as true.
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    # Everything the image is built from, so no change to it goes undeployed,
    # and nothing else.
    assert _image_sources() == {
        "requirements.txt",
        "app/**",
        "alembic.ini",
        "alembic/**",
        "scripts/**",
    }
    assert set(triggers["push"]["paths"]) == _image_sources() | {"Dockerfile", ".dockerignore"}


def test_its_token_can_read_the_code_push_the_image_and_log_in_to_azure(workflow, job):
    assert workflow["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
    }
    assert "permissions" not in job


def test_deploys_never_overlap_and_one_is_never_cancelled(workflow):
    assert workflow["concurrency"] == {"group": "deploy-azure", "cancel-in-progress": False}


def test_it_runs_in_the_environment_azure_trusts_bounded_in_time(job):
    # The Entra app's federated credential trusts this environment's subject,
    # and the environment admits main only.
    assert job["environment"]["name"] == "production-azure"
    assert job["if"] == "github.repository == 'Atreyeed02/Keel'"
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["timeout-minutes"] <= 30
    assert job["defaults"]["run"]["shell"] == "bash"


def test_secrets_reach_only_the_registry_login_and_azure_login(job):
    for step in job["steps"]:
        # Never in a run line, a condition or a name: only an action's inputs
        # or a step's env, where no shell expands them.
        for key, value in step.items():
            if key not in {"with", "env"}:
                assert "secrets." not in str(value), step
    holders = {
        step.get("name"): {
            key: value
            for section in ("with", "env")
            for key, value in step.get(section, {}).items()
            if "secrets." in str(value)
        }
        for step in job["steps"]
    }
    holders = {name: found for name, found in holders.items() if found}
    assert holders == {
        "Log in to ghcr.io": {"TOKEN": "${{ secrets.GITHUB_TOKEN }}"},
        "Log in to Azure": {
            "client-id": "${{ secrets.AZURE_CLIENT_ID }}",
            "tenant-id": "${{ secrets.AZURE_TENANT_ID }}",
            "subscription-id": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
        },
    }
    # The registry token goes to docker on stdin, never on its command line.
    assert _step(job, "Log in to ghcr.io")["run"].endswith("--password-stdin")
    # No step handles DATABASE_URL: it's a Container Apps secret, not GitHub's.
    assert all("DATABASE_URL" not in str(step) for step in job["steps"])
    assert "DATABASE_URL" not in str(job.get("env", {}))


def test_actions_are_pinned_to_a_commit_with_their_version():
    uses = re.findall(r"^\s*(?:- )?uses: (.+)$", WORKFLOW.read_text(encoding="utf-8"), re.MULTILINE)
    assert len(uses) == 2
    for line in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", line), line


def test_it_deploys_the_digest_it_pushed_once_anyone_can_pull_it(job):
    build = _step(job, "Build and push the image")["run"]
    assert '--tag "${IMAGE}:${GITHUB_SHA}" --tag "${IMAGE}:main"' in build
    assert 'echo "ref=${IMAGE}@${digest}" >> "$GITHUB_OUTPUT"' in build
    assert job["env"]["IMAGE"] == "ghcr.io/atreyeed02/keel"
    # Checked with no login at all, before Azure is touched.
    check = _step(job, "Check the image can be pulled without a login")
    assert 'DOCKER_CONFIG="$(mktemp -d)"' in check["run"]
    steps = job["steps"]
    login = next(
        i for i, step in enumerate(steps) if step.get("uses", "").startswith("azure/login@")
    )
    assert steps.index(check) < login
    # Every step that changes Azure deploys the pushed digest, never a tag.
    for name in ("Point keel-migrate at the image", "Point keel at the image"):
        assert _step(job, name)["env"]["REF"] == "${{ steps.image.outputs.ref }}"


def test_the_migrations_finish_before_the_app_moves(job):
    migrate = _index(job, "az containerapp job start")
    app = _index(job, '"app.serve", "--no-migrate"')
    health = _index(job, '{"status":"ok","db":"up"}')
    assert _index(job, '"alembic", "upgrade", "head"') < migrate < app < health
    # Within 10 minutes, and only a success lets the run go on.
    run = _runs(job)[migrate]
    assert "deadline=$((SECONDS + 600))" in run
    assert re.search(r"^\s*Succeeded\)\n\s*echo .*\n\s*break$", run, re.MULTILINE)
    assert re.search(
        r"^\s*Failed \| Stopped \| Degraded\)\n\s*echo .*\n\s*exit 1$", run, re.MULTILINE
    )
    for step in job["steps"]:
        assert "continue-on-error" not in step and "if" not in step


def test_the_job_only_migrates_and_the_app_only_serves_on_8000(job):
    job_update = _runs(job)[_index(job, '"alembic", "upgrade", "head"')]
    assert 'command: ["python", "-m", "alembic", "upgrade", "head"]' in job_update
    assert 'az containerapp job show -n "$JOB"' in job_update
    app_update = _runs(job)[_index(job, '"app.serve", "--no-migrate"')]
    assert 'command: ["python", "-m", "app.serve", "--no-migrate"]' in app_update
    assert "configuration: {ingress: {targetPort: 8000}}" in app_update
    # Each sends its own container back with only the image and command
    # changed, so its env vars, secret reference and resources stay.
    for run in (job_update, app_update):
        assert "--query 'properties.template.containers[0]' -o json" in run
        assert ". + {image: $image, command: [" in run
        assert "az rest --method patch" in run
    assert job["env"]["JOB"] == "keel-migrate"
    assert job["env"]["APP"] == "keel"
    assert job["env"]["RESOURCE_GROUP"] == "rg-keel"


def test_only_the_exact_healthy_body_from_the_new_revision_passes(job):
    health = _step(job, "Wait for /health to report a live database")
    run = health["run"]
    assert 'expected=\'{"status":"ok","db":"up"}\'' in run
    assert 'if [ "$body" = "$expected" ]; then' in run
    assert "--query properties.latestReadyRevisionName" in run
    assert health["env"]["REVISION"] == "${{ steps.app.outputs.revision }}"
    assert "deadline=$((SECONDS + 180))" in run
    # The address comes from Azure, not from the file.
    assert "--query properties.configuration.ingress.fqdn" in run
    assert "azurecontainerapps.io" not in WORKFLOW.read_text(encoding="utf-8")


# --- Waiting for CI, and retrying a push ---------------------------------------

SHA = "0123456789abcdef0123456789abcdef01234567"
REPO = "Atreyeed02/Keel"
DIGEST = "sha256:" + "a" * 64

# Git Bash on Windows; never Windows' own bash.exe, which starts WSL instead.
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(
    BASH is None or "system32" in BASH.lower(), reason="needs bash to run the workflow's scripts"
)

# The fakes answer from a file, one line per call; later calls get the last
# line. They record every call, and `sleep` records how long it was asked to
# wait instead of waiting. Bash built-ins only: starting a process is slow
# on Windows.
_ANSWER = """
answer() {
  local n=0 lines
  [ ! -f "$FAKES/$1.count" ] || read -r n < "$FAKES/$1.count"
  n=$((n + 1))
  echo "$n" > "$FAKES/$1.count"
  mapfile -t lines < "$FAKES/$1"
  if [ "$n" -le "${#lines[@]}" ]; then line="${lines[n - 1]}"; else line="${lines[-1]}"; fi
}
"""
FAKES = {
    # Answers only a query about CI's push runs on this repository's exact
    # commit, as --jq's "<status> <conclusion>" lines; "-" is no run at all,
    # "ERR" a call that fails. Any other query finds nothing, as GitHub would.
    "gh": _ANSWER
    + """
printf '%s\\n' "$*" >> "$FAKES/gh_calls"
case " $* " in *" --repo $GITHUB_REPOSITORY "*) ;; *) exit 0 ;; esac
case " $* " in *" --workflow ci.yml "*) ;; *) exit 0 ;; esac
case " $* " in *" --event push "*) ;; *) exit 0 ;; esac
case " $* " in *" --commit $GITHUB_SHA "*) ;; *) exit 0 ;; esac
answer gh_answers
if [ "$line" = ERR ]; then echo "HTTP 502: Bad Gateway" >&2; exit 1; fi
[ "$line" = "-" ] || printf '%s\\n' "$line"
""",
    # `push` succeeds or fails ("unknown blob") as gh_answers says; the rest
    # succeeds, and imagetools reports a digest.
    "docker": _ANSWER
    + """
printf '%s\\n' "$*" >> "$FAKES/docker_calls"
case "$1" in
  push)
    answer push_answers
    if [ "$line" = ok ]; then echo "pushed $2"; exit 0; fi
    echo "unknown blob"
    exit 1
    ;;
  buildx) printf 'sha256:%s\\n' "${DIGEST#sha256:}" ;;
esac
""",
    "sleep": 'printf \'%s\\n\' "$1" >> "$FAKES/sleeps"\n',
}


def _run(script: str, tmp_path: Path, answers: dict[str, list[str]]) -> subprocess.CompletedProcess:
    """A step's script as the runner runs it, with the fakes first on PATH."""
    for name, body in FAKES.items():
        fake = tmp_path / name
        fake.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8", newline="\n")
        fake.chmod(0o755)
    for name, lines in answers.items():
        (tmp_path / name).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    preamble = 'export FAKES="$PWD" PATH="$PWD:$PATH" GITHUB_OUTPUT="$PWD/output"\n'
    (tmp_path / "step.sh").write_text(preamble + script, encoding="utf-8", newline="\n")
    env = {
        **os.environ,
        "GITHUB_SHA": SHA,
        "GITHUB_REPOSITORY": REPO,
        "IMAGE": "ghcr.io/atreyeed02/keel",
        "DIGEST": DIGEST,
    }
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _lines(tmp_path: Path, name: str) -> list[str]:
    path = tmp_path / name
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _wait(wait_job: dict, tmp_path: Path, answers: list[str]) -> subprocess.CompletedProcess:
    (step,) = wait_job["steps"]
    result = _run(step["run"], tmp_path, {"gh_answers": answers})
    # Every question was about CI's push runs on exactly this commit.
    for call in _lines(tmp_path, "gh_calls"):
        assert call.startswith(f"run list --repo {REPO} --workflow ci.yml --event push"), call
        assert f" --commit {SHA} --limit 1 " in call, call
    return result


def _build(job: dict, tmp_path: Path, answers: list[str]) -> subprocess.CompletedProcess:
    return _run(_step(job, "Build and push the image")["run"], tmp_path, {"push_answers": answers})


def _pushed(tmp_path: Path) -> list[str]:
    calls = _lines(tmp_path, "docker_calls")
    return [call.split()[1] for call in calls if call.startswith("push ")]


def test_the_deploy_starts_only_after_ci_passed_on_its_commit(workflow, job, wait_job):
    assert list(workflow["jobs"]) == ["wait-for-ci", "deploy"]
    assert job["needs"] == "wait-for-ci"
    assert "needs" not in wait_job
    # Skipped on a fork like the deploy itself, and for a run by hand too:
    # neither job has a condition on the event.
    assert wait_job["if"] == job["if"] == "github.repository == 'Atreyeed02/Keel'"
    assert wait_job["runs-on"] == "ubuntu-24.04"
    assert wait_job["defaults"]["run"]["shell"] == "bash"
    # The script waits 25 minutes at most; the job's own limit is a little
    # more, for the API calls.
    assert 25 < wait_job["timeout-minutes"] <= 30
    # It relies on CI running on every push to main, whatever changed.
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    ci_push = ci.get("on", ci.get(True))["push"]
    assert ci_push == {"branches": ["main"]}


def test_waiting_for_ci_can_only_read_actions_runs(wait_job):
    assert wait_job["permissions"] == {"actions": "read"}
    assert "environment" not in wait_job
    assert "secrets." not in str(wait_job)
    (step,) = wait_job["steps"]
    assert "uses" not in step
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}"}


def test_waiting_for_ci_asks_about_this_exact_commit_and_accepts_only_success(wait_job):
    (step,) = wait_job["steps"]
    run = step["run"]
    assert "--workflow ci.yml --event push \\\n" in run
    assert '--commit "$GITHUB_SHA" --limit 1' in run
    assert re.search(
        r'if \[ "\$conclusion" = "success" \]; then\n\s*echo .*\n\s*exit 0\n\s*fi\n'
        r'\s*echo "::error::.*"\n\s*exit 1$',
        run,
        re.MULTILINE,
    )
    assert "continue-on-error" not in step


@needs_bash
@pytest.mark.parametrize(
    "answers, polls",
    [
        (["completed success"], 1),
        (["-", "queued ", "in_progress ", "completed success"], 4),
        # A CI run that appears just inside the 5 minutes.
        (["-"] * 20 + ["completed success"], 21),
    ],
)
def test_waiting_for_ci_passes_once_ci_succeeded_on_this_commit(wait_job, tmp_path, answers, polls):
    result = _wait(wait_job, tmp_path, answers)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"CI passed on {SHA}" in result.stdout
    assert len(_lines(tmp_path, "gh_calls")) == polls
    assert _lines(tmp_path, "sleeps") == ["15"] * (polls - 1)


@needs_bash
@pytest.mark.parametrize(
    "conclusion",
    ["failure", "cancelled", "skipped", "timed_out", "action_required", "neutral", "stale", ""],
)
def test_waiting_for_ci_stops_the_deploy_at_once_unless_ci_succeeded(
    wait_job, tmp_path, conclusion
):
    result = _wait(wait_job, tmp_path, ["in_progress ", f"completed {conclusion}"])
    assert result.returncode == 1
    assert f"::error::CI on {SHA} ended {conclusion}; nothing was deployed" in result.stdout
    assert _lines(tmp_path, "sleeps") == ["15"]


@needs_bash
def test_waiting_for_ci_gives_up_when_ci_never_starts_on_this_commit(wait_job, tmp_path):
    result = _wait(wait_job, tmp_path, ["-"])
    assert result.returncode == 1
    assert f"::error::CI hasn't started on {SHA} within 5 minutes" in result.stdout
    assert _lines(tmp_path, "sleeps") == ["15"] * 20


@needs_bash
@pytest.mark.parametrize(
    "answers, passes, polls, message",
    [
        # A failed call is asked again; the deploy goes on once CI passed.
        (["ERR", "in_progress ", "ERR", "completed success"], True, 4, f"CI passed on {SHA}"),
        # GitHub never answering is bounded by the 25 minutes, not the 5.
        (["ERR"], False, 101, "didn't finish within 25 minutes (unknown)"),
        # A failure at the 5-minute mark doesn't count as "no run"; the next
        # answer of no run does.
        (["-"] * 20 + ["ERR", "-"], False, 22, "hasn't started on"),
    ],
    ids=["error then success", "always erroring", "error at 5 minutes"],
)
def test_a_failed_call_to_github_is_asked_again_at_the_next_poll(
    wait_job, tmp_path, answers, passes, polls, message
):
    result = _wait(wait_job, tmp_path, answers)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert message in result.stdout
    assert f"::warning::asking GitHub about CI on {SHA} failed" in result.stdout
    assert len(_lines(tmp_path, "gh_calls")) == polls
    assert _lines(tmp_path, "sleeps") == ["15"] * (polls - 1)


@needs_bash
def test_waiting_for_ci_gives_up_when_ci_never_finishes(wait_job, tmp_path):
    result = _wait(wait_job, tmp_path, ["in_progress "])
    assert result.returncode == 1
    assert f"::error::CI on {SHA} didn't finish within 25 minutes (in_progress)" in result.stdout
    assert _lines(tmp_path, "sleeps") == ["15"] * 100


def test_pushes_are_retried_but_a_push_that_keeps_failing_still_fails(job):
    build = _step(job, "Build and push the image")["run"]
    # Both tags go through the retry, and nothing else pushes.
    assert build.count("docker push") == 1
    both = r'^push "\$\{IMAGE\}:\$\{GITHUB_SHA\}"\npush "\$\{IMAGE\}:main"$'
    assert re.search(both, build, re.MULTILINE)
    assert "for attempt in 1 2 3; do" in build
    gives_up = r'echo "::error::pushing \$1 failed 3 times"\n\s*return 1$'
    assert re.search(gives_up, build, re.MULTILINE)
    assert "|| true" not in build and "set +e" not in build


@needs_bash
@pytest.mark.parametrize(
    "answers, sleeps",
    [
        (["ok"], []),
        (["fail", "ok"], ["10"]),
        (["fail", "fail", "ok"], ["10", "30"]),
        # The second tag is retried as well.
        (["ok", "fail", "fail", "ok"], ["10", "30"]),
    ],
)
def test_a_push_that_fails_is_tried_again(job, tmp_path, answers, sleeps):
    result = _build(job, tmp_path, answers)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _lines(tmp_path, "sleeps") == sleeps
    tags = [f"ghcr.io/atreyeed02/keel:{SHA}", "ghcr.io/atreyeed02/keel:main"]
    assert sorted(set(_pushed(tmp_path))) == sorted(tags)
    assert _pushed(tmp_path)[-1] == tags[1]
    assert _lines(tmp_path, "output") == [f"ref=ghcr.io/atreyeed02/keel@{DIGEST}"]


@needs_bash
@pytest.mark.parametrize(
    "answers, tag", [(["fail"], SHA), (["ok", "fail"], "main")], ids=["commit tag", "main tag"]
)
def test_a_push_that_fails_three_times_fails_the_step(job, tmp_path, answers, tag):
    result = _build(job, tmp_path, answers)
    assert result.returncode != 0
    assert f"::error::pushing ghcr.io/atreyeed02/keel:{tag} failed 3 times" in result.stdout
    assert _lines(tmp_path, "sleeps") == ["10", "30"]
    assert _pushed(tmp_path).count(f"ghcr.io/atreyeed02/keel:{tag}") == 3
    # Nothing after the push ran: no digest, no output for the later steps.
    assert not any(call.startswith("buildx") for call in _lines(tmp_path, "docker_calls"))
    assert _lines(tmp_path, "output") == []
