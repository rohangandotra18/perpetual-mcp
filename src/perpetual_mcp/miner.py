"""Find repeated sequences of tool calls and work out how data moves between their steps.

For every argument in a repeated sequence, compare its values across all the times it ran:
  came from an earlier step's result  -> read it from that result
  same every time                     -> keep it fixed
  different every time                -> make it an input of the new tool
  written or picked by the agent
  after reading earlier results       -> stop the sequence before this step
A step that shares nothing with the steps before it also ends the sequence: it starts a new chore.
"""
import json

MIN_REPEATS, MAX_STEPS, GAP_SECONDS = 3, 8, 15 * 60
HIDDEN = "[hidden by perpetual]"
MISSING = object()


def segments(calls):
    """Split the log where the session changes, a call fails, or there is a long pause."""
    out, cur = [], []
    for c in calls:
        if cur and (c["session"] != cur[-1]["session"] or c["ts"] - cur[-1]["ts"] > GAP_SECONDS):
            out.append(cur)
            cur = []
        if c["ok"]:
            cur.append(c)
        elif cur:
            out.append(cur)
            cur = []
    return out + [cur] if cur else out


def is_loop(gram):
    """A B A B is the sequence A B done twice, not a new sequence."""
    return any(len(gram) % n == 0 and gram[:n] * (len(gram) // n) == gram for n in range(1, len(gram)))


def contains(big, small):
    return any(big[i:i + len(small)] == small for i in range(len(big) - len(small) + 1))


def repeated(calls, n):
    """Every sequence of n tools, with its non-overlapping occurrences."""
    found = {}
    for seg in segments(calls):
        names, last_end = tuple(c["tool"] for c in seg), {}
        for i in range(len(seg) - n + 1):
            gram = names[i:i + n]
            if i >= last_end.get(gram, 0) and not is_loop(gram):
                found.setdefault(gram, []).append(seg[i:i + n])
                last_end[gram] = i + n
    return found


def leaves(value, path=()):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from leaves(v, path + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value[:50]):
            yield from leaves(v, path + (i,))
    else:
        yield path, value


def same(values):
    return all(type(v) is type(values[0]) and v == values[0] for v in values)


def find_source(values, runs, k):
    """The (step, path) whose result held this value in every run, nearest step first."""
    for j in range(k - 1, -1, -1):
        for path, v in leaves(runs[0][j]["result"]):
            if path and type(v) is type(values[0]) and v == values[0] and "_truncated" not in path and all(
                    dig(run[j]["result"], path) == val for run, val in zip(runs, values)):
                return {"from_step": j, "path": list(path)}
    if all(isinstance(v, str) and v.startswith("http") for v in values):  # agents often drop a link's #section
        for j in range(k - 1, -1, -1):
            for path, _ in leaves(runs[0][j]["result"]):
                src = {"from_step": j, "path": list(path), "drop_section": True}
                if path and all(read(run[j]["result"], src) == v for run, v in zip(runs, values)):
                    return src
    return None


def read(output, src):
    """The value a step takes from an earlier step's result."""
    value = dig(output, src["path"])
    return value.partition("#")[0] if src.get("drop_section") and isinstance(value, str) else value


def dig(value, path):
    for p in path:
        try:
            value = value[p]
        except (KeyError, IndexError, TypeError):
            return MISSING
    return value


def agent_wrote(values, runs, k):
    """True if the agent probably needed earlier results to come up with these values."""
    for run, v in zip(runs, values):
        if v is MISSING or isinstance(v, (bool, float)) or v is None:
            continue
        text = v if isinstance(v, str) else json.dumps(v)
        if len(text) > 80 or "\n" in text:
            return True
        if len(text) >= 4 and any(text in json.dumps(run[j]["result"], ensure_ascii=False) for j in range(k)):
            return True
    return False


def compile_runs(runs, schemas):
    """Turn several runs of one sequence into steps plus an input schema. None if under 2 steps survive."""
    steps, inputs, seen = [], {}, []  # seen: (values, input name)
    for k in range(len(runs[0])):
        tool, args, new = runs[0][k]["tool"], {}, []
        for key in dict.fromkeys(a for run in runs for a in run[k]["args"]):
            values = [run[k]["args"].get(key, MISSING) for run in runs]
            present = MISSING not in values
            fixed = present and same(values)
            hidden = any(v is not MISSING and HIDDEN in json.dumps(v) for v in values)
            source = None
            if present and k and not hidden and isinstance(values[0], (str, int, float)) and not isinstance(values[0], bool):
                if not fixed or (isinstance(values[0], str) and len(values[0]) >= 8):
                    source = find_source(values, runs, k)
            reused = next((name for vals, name in seen + new if not hidden and vals == values), None)
            if source:
                args[key] = source
            elif fixed and not hidden:
                args[key] = {"value": values[0]}
            elif reused:
                args[key] = {"input": reused}
            elif k and not hidden and agent_wrote(values, runs, k):
                return finish(steps, inputs)
            else:
                taken = set(inputs) | {n for _, n in new}
                name = key if key not in taken else f"{key}_{k + 1}"
                args[key] = {"input": name}
                new.append((values, name))
        if k and args and len(new) == len(args) and not any(HIDDEN in json.dumps(run[k]["args"]) for run in runs):
            return finish(steps, inputs)
        for values, name in new:
            key = next(a for a, b in args.items() if b == {"input": name})
            inputs[name] = {"schema": plain_schema(schemas.get(tool, {}), key), "required": MISSING not in values}
        seen += new
        steps.append({"tool": tool, "args": args})
    return finish(steps, inputs)


def plain_schema(schema, key):
    prop = (schema.get("properties") or {}).get(key)
    return prop if isinstance(prop, dict) and "$ref" not in json.dumps(prop) else {}


def finish(steps, inputs):
    if len(steps) < 2 or is_loop(tuple(s["tool"] for s in steps)):
        return None
    return {"steps": steps, "inputs": inputs}


def suggest(calls, schemas, existing=(), min_repeats=MIN_REPEATS):
    """Repeated sequences worth compiling, the ones that explain the most calls first."""
    calls = [c for c in calls if c["tool"] in schemas]
    found = [(gram, runs) for n in range(MAX_STEPS, 1, -1) for gram, runs in repeated(calls, n).items()
             if len(runs) >= min_repeats]
    found.sort(key=lambda f: -len(f[0]) * len(f[1]))  # stable, so longer sequences win ties
    out, covered = [], [tuple(s["tool"] for s in spec["steps"]) for spec in existing]

    def is_covered(gram):
        # c * 2 also rules out shifted copies: B A and A B A are A B seen from another starting point.
        return any(contains(c * 2, gram) for c in covered)

    for gram, runs in found:
        if is_covered(gram):
            continue
        spec = compile_runs(runs, schemas)
        names = tuple(s["tool"] for s in spec["steps"]) if spec else None
        if spec and not is_covered(names):
            covered.append(names)
            out.append({**spec, "repeats": len(runs)})
    return out
