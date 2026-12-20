# Review policy

pr-review reads this file from the PR's base branch, never the PR's own copy.

## Dimensions

- correctness: logic, error and edge paths, state machines, resource lifetime; UF2 and MSC input bounds and arithmetic
- flash and boot safety: what a change can erase, write or protect, update recovery, the boot decision and app handoff
- concurrency: interrupt and thread safety, shared state, ordering, reentrancy
- hardware conformance: register use against the reference manual, datasheet and errata through the read-doc skill, a
  missing erratum workaround included
- API, compatibility and conventions: the `board_api.h` contract every port implements, code only some configurations
  compile, docs kept in step, the repository's conventions, `.clang-format` and each file's own line endings included

## What counts as a defect

- A UF2 block or MSC write field used on a reachable path before the block is validated and the field bounded.
- An erase or write that can reach the bootloader region outside self-update.
- A wrong application start address.
- A linker script, or a board's flash or RAM size, that does not match the target MCU.
- A jump to the application without validating it first.
- An application handoff where interrupt, clock, peripheral or CPU state the bootloader changed, and the port's
  teardown does not restore, breaks the application.
- Port-specific hardware access introduced into shared bootloader logic instead of the `board_api.h` interface; the
  established logging-backend exceptions stay.
- A board whose pins, USB IDs or name disagree with the board's other files.
- Not a defect: vendor SDK code that keeps its upstream style; a modified vendor file is otherwise reviewed like local
  code.

## Evidence

Every finding names `file:line` and a concrete trigger, the inputs or state that reach it, with its consequence.
A hardware claim cites the document and section read through `read-doc`; a lookup that could not run is pending, and an
unavailable or missing document keeps the finding at low confidence, naming the document. A finding with no reproducible
path is not a defect, nor is a hardware claim the documents read refute, or one left undocumented after every relevant
document was read unless a reproduction on hardware, a reviewer's own included, shows it.

## Leave to CI

Do not repeat what CI and pre-commit already report (build, test, HIL, whitespace, end-of-file, spelling and
static-analysis failures); a cause you verified independently is still a finding. Report what they cannot see: flash
or boot logic that builds clean but bricks a board, register use against the documents, and boards no roster board
runs. Code size is never estimated from a diff.

## Limits

- nits: 5
