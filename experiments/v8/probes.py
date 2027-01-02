"""Two repeated pairs, measured only in the controller's isolated runner."""
import json
from .common import BASE, clean, digest, read, require, save, strict_value

JSON_FIELDS = ("control_input", "test_input", "control_expected", "test_expected", "prediction")

def changed_fact(target, observed):
    """An unchanged number alongside a cosmetic boolean is not a measured improvement."""
    if isinstance(target, dict):
        other = observed if isinstance(observed, dict) else {}
        return any(changed_fact(v, other.get(k)) for k, v in target.items())
    if isinstance(target, list):
        other = observed if isinstance(observed, list) else []
        return any(changed_fact(v, other[i] if i < len(other) else None) for i, v in enumerate(target))
    if digest(target) == digest(observed):
        return False
    value = target
    return type(value) in (float, int) or (isinstance(value, str) and
        value.strip().casefold() not in ("", "true", "false", "different", "same", "pass", "fail"))


OBSERVER = r'''import json, resource, sys
resource.setrlimit(resource.RLIMIT_FSIZE, (2000000, 2000000))
code, data = sys.argv[1:]
sys.argv[:] = ["probe"]
namespace = {"__name__": "measurement"}
touched = set()
roots = ("agent_runtime", "control_plane_core")
def trace(frame, event, arg):
    if event == "call":
        module = frame.f_globals.get("__name__")
        if (isinstance(module, str) and module.split(".")[0] in roots
                and frame.f_code.co_name != "<module>"):
            touched.add(module)
def cli(event, args):
    if event == "subprocess.Popen":
        argv = args[1]
        if (isinstance(argv, (list, tuple)) and "-m" in argv and
                any(isinstance(v, str) and v.split(".")[0] in roots for v in argv)):
            touched.add("cli")
sys.addaudithook(cli)
exec(compile(code, "<observation>", "exec"), namespace)
touched.clear()
sys.setprofile(trace)
try:
    value = namespace["observe"](json.loads(data))
finally:
    sys.setprofile(None)
if not touched:
    raise RuntimeError("No product call observed")
print(json.dumps({"value": value, "calls": sorted(touched)[:20]}, allow_nan=False, sort_keys=True))
'''


def validate_probe(result):
    if result["verdict"] != "ready":
        return "Use ready, need_context or blocked."
    if not result["invariant"].strip():
        return "State the general externally measurable invariant in plain language."
    source = result["program"]
    if ("\x00" in source or "def observe(" not in source or len(source.encode()) > 32000 or
            not any(x in source for x in ("agent_runtime", "control_plane_core"))):
        return "Provide a complete Python module with def observe(case) exercising real product behavior."
    try:
        values = {k: digest(strict_value(result[k])) for k in JSON_FIELDS}
    except (ValueError, RuntimeError, TypeError):
        return "All five fields must be valid JSON-encoded strings including quotes for textual observations."
    if len(result["semantic"].strip()) < 12:
        return "Explain the operational meaning and why a superficial change will not pass."
    facts = [strict_value(result[k]) for k in ("control_expected", "test_expected", "prediction")]
    if not all(isinstance(v, dict) and v for v in facts) or not changed_fact(facts[1], facts[2]):
        return "Use nonempty observation objects. Extract a meaningful nonboolean value in test_expected that differs from prediction."
    if values["control_input"] == values["test_input"] or values["test_expected"] == values["prediction"]:
        return "Distinguish both inputs and the two competing expectations for test_input."


def observe_once(runner, repo, revision, spec, target):
    from agent_runtime.verification import ObservationRejected
    try:
        with repo.snapshot(revision) as folder:
            result = runner.command(["python3", "-B", "-S", "-c", OBSERVER,
                                     spec["program"], spec[target + "_input"]], folder)
    except ObservationRejected as exc:
        return dict(error=clean(exc, 200))
    if result.returncode in (125, 126, 127):
        raise SystemExit("Podman launch failed. Inspect the runtime, then repeat the command.")
    if result.returncode or result.stderr:
        return dict(error=f"exit {result.returncode}", detail=clean(result.stderr[-600:].decode(errors="replace")))
    try:
        if len(result.stdout) <= 4800:
            obj = strict_value(result.stdout)
            if (isinstance(obj, dict) and set(obj) == {"calls", "value"} and
                    isinstance(obj["calls"], list) and obj["calls"] and
                    all(isinstance(s, str) for s in obj["calls"]) and
                    len(json.dumps(obj["value"])) <= 1700):
                return obj
    except (TypeError, RuntimeError, ValueError):
        pass
    return dict(error="Missing, overlong or malformed observation")


def classify(spec, observations):
    """The host compares predeclared expectations. Neither exit failure nor a crash proves a defect."""
    if spec["verdict"] != "ready":
        return "UNVERIFIED"
    if set(observations) != {"control", "test"}:
        return "UNVERIFIED"
    actual = {}
    for key, rows in observations.items():
        if len(rows) != 2 or not all("value" in r and r.get("calls") and not r.get("error") for r in rows):
            return "UNVERIFIED"
        values = {digest(row["value"]) for row in rows}
        if len(values) != 1:
            return "UNVERIFIED"
        actual[key] = values.pop()
    if actual["control"] != digest(strict_value(spec["control_expected"])):
        return "UNVERIFIED"
    if actual["test"] == digest(strict_value(spec["prediction"])):
        return "CONFIRMED"
    if actual["test"] == digest(strict_value(spec["test_expected"])):
        return "CONTRADICTED"
    return "UNVERIFIED"


def run_probe(trial, repo, revision, case, spec):
    from agent_runtime.verification import Verification
    data = {}
    if spec["verdict"] == "ready":
        runner = Verification({**trial.policy["execution"], "timeout": 35})
        require(runner.config["kind"] == "podman", "No host execution of probes.")
        runner.preflight()
        print("  Probe", case, "|", revision[:12], "| two isolated pairs", flush=True)
        for key in ("control", "test"):
            data[key] = [observe_once(runner, repo, revision, spec, key) for _ in range(2)]
    return dict(revision=revision, case=case, spec=digest(spec), observations=data, status=classify(spec, data))


def print_measurement(out, details=False):
    status = out["status"]
    if status == "CONTRADICTED" and out["revision"] != BASE:
        status = "EXPECTED_OBSERVATION"
    print(out["case"], status, "| revision", out["revision"][:12])
    for key, runs in out["observations"].items():
        print("  ", key, clean([r.get("value", r.get("error")) for r in runs], 3600))
        if details:
            for r in runs:
                print("    ", clean(r.get("detail", r.get("calls", r.get("error")))))


def replay_cases(trial, repo, revision, keys, label):
    """Recheck the original probes after each stage. Never rewrite baseline evidence."""
    cases = read(trial.plan)["cases"]
    outcomes = {}
    for key in keys:
        spec = cases[key]["probe"]["result"]
        out = run_probe(trial, repo, revision, key, spec)
        print_measurement(out)
        if out["status"] != "CONTRADICTED":
            print("  Target", clean(spec["invariant"]), "| expected control",
                  clean(spec["control_expected"]), "| expected test", clean(spec["test_expected"]))
        outcomes[key] = out
    folder = trial.home / "replays"
    folder.mkdir(exist_ok=True, mode=0o700)
    save(folder / (label + "-" + revision + ".json"), outcomes)
    return outcomes


def assigned(trial, task_id):
    return read(trial.plan)["result"]["items"][int(task_id.split("-")[1])-1]["ids"]


def check_replays(trial, engine, doc):
    earlier = [k for task in engine.state["completed"] for k in assigned(trial, task)]
    active = assigned(trial, doc["item"]["id"])
    if doc["base"] != BASE:
        base_checks = replay_cases(trial, engine.repo, doc["base"], active, "before")
        require(all(o["status"] == "CONFIRMED" for o in base_checks.values()),
                "A later issue no longer reproduces on this base. Review overlap before approving.")
    outcomes = replay_cases(trial, engine.repo, doc["head"], earlier + active, "candidate")
    require(all(o["status"] == "CONTRADICTED" for o in outcomes.values()),
            "An original observation still fails or differs from its declared target. Approval withheld. Inspect --probes, then replan or reject.")
    return digest(outcomes)
