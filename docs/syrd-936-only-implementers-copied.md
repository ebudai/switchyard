# SYRD-936: only a plan's own implementers are copied from ops, pinned deterministically

Audit's correction on SYRD-934. `compose_legacy_workflow` describes an undescribed role as a copy of a shipped
implementer only when the role is one of `plan.implementer_roles`; every other undescribed role is refused. The code was
right, but nothing deterministic pinned it. Audit's OWNANYKIND mutant (copy any undescribed referenced role) was killed
in one run of `new_project_custom_roles_test` in three: the only refusal that caught it listed roles in set order, so
whether the check failed depended on the hash seed.

No product code changes. `tests/new_project_custom_roles_test.py` gains two cases.
- **Two auditors of the project's own** (`qa`, `bravo`) beside ops: refused with "roles ['bravo', 'qa'] act in this
  tenant's workflow but have no description", in sorted order, and with no workflow composed. Neither is described as
  a copy of ops.
- **One auditor of its own beside the plan's own implementers** (gameplay, ops): only `qa` is refused.

The candidate's checks now run under three fixed hash seeds (0, 1 and 4242). Each run is checked, and the
undescribed-role answers must be identical across them.

## Evidence

- **The suite** passes 3 runs of 3, under outer `PYTHONHASHSEED` 0, 1 and 777.
- **Mutants,** each run three times under those outer seeds, killed by an assertion every time:
  - OWNANYKIND (any undescribed referenced role copied, iterated from the set);
  - the same with the set sorted;
  - the undescribed roles named in set order rather than sorted.
- **SYRD-934's 16 mutants** are still all killed.
