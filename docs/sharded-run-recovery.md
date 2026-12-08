# Recover a local split run

Give the first run a new checkpoint directory on a local filesystem. Its parent
must already exist. Keep the whole directory, including `attempts/`, until CI
has collected the reports and artifacts.

```sh
optics execute ./suite --on PH1 PH2 --split --checkpoint ./run-state
optics execute ./suite --on PH1 PH2 --split --resume ./run-state
```

Use the same Optics release, effective project inputs, case selectors and device
configuration on resume. Keep project files and runtime inputs stable while the
pool is active. Optics checks a single fingerprint of the loaded inputs before
starting workers. The checkpoint has report events and links to original
captures. Handle it as you would the original run output.

| What the pool recorded | What resume does |
| --- | --- |
| A settled result | Restores the result, device and original attempt, including failures |
| No assignment | Queues the case for a fresh worker |
| An assignment with no settled result | Reports an interrupted error with its last device and attempt |

The pool records assignments before sending them to a worker. A displayed result
can appear before the pool settles the case. Local worker loss still follows the
live pool's reassignment rules. After parent death, the assignment may represent
an action the application already received. Wait for the old workers to exit
and check the application's state before opting into replay:

```sh
optics execute ./suite --on PH1 PH2 --split --resume ./run-state --replay-interrupted
```

This replays all still interrupted cases. It can repeat an external action.
Settled results stay committed. If the pool dies during replay, the same rules
apply to the latest assignment. Keep the application and test data safe for any
actions you opt to repeat.

Each process uses fresh local Playwright sessions and an isolated attempt
directory. Use independent browser cases which start with `Launch App` and an
HTTP(S) URL in the case or its per-case setup. Set up all required browser and
application state within that unit. Browser state can persist between cases
within one worker, so do not rely on another case to log in or change data.
Per-case teardown runs through the existing lifecycle. Suite setup and teardown,
shared variable writes, cross-device meetings, dynamic flow keywords, repeats,
leased devices, remote and persistent browsers, and vision or AI steps are
outside the supported recovery suite.

Read `junit_output.xml` and `report.html` in the checkpoint directory after the
command returns. A subsequent resume can rebuild both even if the previous
process died during publication. Failure captures stay under their original
attempt and device. A failed, interrupted or unrun case yields exit code 1.
Invalid or already owned checkpoints yield exit code 3. Successful settled
cases yield exit code 0 when the suite has no remaining problems.
