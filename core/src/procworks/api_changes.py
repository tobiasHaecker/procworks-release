# SPDX-License-Identifier: BUSL-1.1
"""Change endpoints for running work: ad-hoc changes of a single instance,
new schema revisions with instance migration, and the bulk migration
assistant.

Every change is validated before it is stored; ad-hoc changes require a
reason and are recorded in the audit log.

Shared state (stores, audit log, auth backend, licensing, runtimes) and the
shared helpers live in :mod:`procworks.api` and are read through the module
at call time (``api._store``, ``api._get_or_404(...)``), so tests and
configuration can replace them. Only what FastAPI needs when the route is
declared -- request/response models, role gates and dependencies in the
signatures -- is imported by name. :mod:`procworks.api` includes ``router``
into the app after all of its own definitions, in a fixed order that is
the route order.
"""

from __future__ import annotations

from typing import NamedTuple

from fastapi import APIRouter, Depends, HTTPException

from procworks import adhoc, api, migration
from procworks import operations as ops
from procworks.api import (
    AdhocDeleteRequest,
    AdhocInsertRequest,
    AdhocRenameRequest,
    BulkMigrateReport,
    BulkMigrateRequest,
    BulkMigrateResult,
    MigrateRequest,
    MigrationAssistantReport,
    MigrationCandidate,
    MigrationReport,
    MigrationTarget,
    RevisionRequest,
    _model,
    _read,
    _run,
    get_principal,
    require_role,
)
from procworks.audit import EventType
from procworks.auth import Principal
from procworks.model import ProcessInstance, ProcessSchema
from procworks.validator import ValidationFinding, element_value_findings, listed_findings

router: APIRouter = APIRouter(route_class=api.TransactionalRoute)


@router.post(
    "/instances/{instance_id}/adhoc/insert",
    response_model=ProcessInstance,
)
def post_adhoc_insert(
    instance_id: str,
    req: AdhocInsertRequest,
    principal: Principal = Depends(require_role("modeler", "admin")),
) -> ProcessInstance:
    """Insert a serial step into one running instance (R1/R2, plus B2).

    ``staff_rule`` is required by the core for the new step (422 with
    ``B2.no-staff`` otherwise) -- a step without one would stand in nobody's
    worklist. Only modeller/admin may change a running case, and a
    real instance needs a ``reason``; both travel into ``ADHOC_INSERTED``
    together with the actor (see :func:`_adhoc_audit_detail`).
    """

    instance = api._get_instance_or_404(instance_id)
    detail = api._adhoc_audit_detail(instance, principal, req.reason)
    schema = api._effective_schema_for(instance)
    before_states = dict(instance.node_states)
    after = api._commit_instance_or_422(
        lambda: adhoc.adhoc_insert_activity(
            instance,
            schema,
            req.after_node_id,
            req.label,
            resolver=api._resolver,
            staff_rule=req.staff_rule,
        )
    )
    if not instance.is_test:
        # Test instances record no audit events (see instance creation).
        detail = {"label": req.label, **detail}
        api._audit.append(
            EventType.ADHOC_INSERTED,
            after.id,
            after.schema_id,
            schema_version=after.schema_version,
            node_id=req.after_node_id,
            label=api._label_of(schema, req.after_node_id),
            detail=detail,
        )
        # An ad-hoc insert can make a mail-bound activity ready -> notify.
        api._after_advance(api._effective_schema_for(after), before_states, after)
    return after


@router.post(
    "/instances/{instance_id}/adhoc/delete",
    response_model=ProcessInstance,
)
def post_adhoc_delete(
    instance_id: str,
    req: AdhocDeleteRequest,
    principal: Principal = Depends(require_role("modeler", "admin")),
) -> ProcessInstance:
    """Remove a not yet reached serial step from one running instance (R1/R2).

    Modeller/admin only, with a reason for a real instance; the actor and the
    reason are recorded in ``ADHOC_DELETED``.
    """

    instance = api._get_instance_or_404(instance_id)
    detail = api._adhoc_audit_detail(instance, principal, req.reason)
    schema = api._effective_schema_for(instance)
    before_states = dict(instance.node_states)
    after = api._commit_instance_or_422(
        lambda: adhoc.adhoc_delete_node(
            instance, schema, req.node_id, resolver=api._resolver
        )
    )
    if not instance.is_test:
        # Test instances record no audit events (see instance creation).
        api._audit.append(
            EventType.ADHOC_DELETED,
            after.id,
            after.schema_id,
            schema_version=after.schema_version,
            node_id=req.node_id,
            label=api._label_of(schema, req.node_id),
            detail=detail,
        )
        # Deleting a node can hand control to a mail-bound successor -> notify.
        api._after_advance(api._effective_schema_for(after), before_states, after)
    return after


@router.post(
    "/instances/{instance_id}/adhoc/rename",
    response_model=ProcessInstance,
)
def post_adhoc_rename(
    instance_id: str,
    req: AdhocRenameRequest,
    principal: Principal = Depends(require_role("modeler", "admin")),
) -> ProcessInstance:
    """Rename a not yet reached step of one running instance (R1/R2).

    Modeller/admin only, with a reason for a real instance; the actor and the
    reason are recorded in ``ADHOC_RENAMED`` next to the new label.
    """

    instance = api._get_instance_or_404(instance_id)
    detail = api._adhoc_audit_detail(instance, principal, req.reason)
    schema = api._effective_schema_for(instance)
    after = api._commit_instance_or_422(
        lambda: adhoc.adhoc_rename_activity(
            instance, schema, req.node_id, req.label, resolver=api._resolver
        )
    )
    if not instance.is_test:
        # Test instances record no audit events (see instance creation).
        api._audit.append(
            EventType.ADHOC_RENAMED,
            after.id,
            after.schema_id,
            schema_version=after.schema_version,
            node_id=req.node_id,
            label=api._label_of(schema, req.node_id),
            detail={"label": req.label, **detail},
        )
    return after


@router.post("/schemas/{schema_id}/revision", response_model=ProcessSchema, dependencies=[_model])
def post_new_revision(
    schema_id: str, req: RevisionRequest, principal: Principal = Depends(get_principal)
) -> ProcessSchema:
    """Start the next revision of a released schema (at most one open draft).

    The stored schemas go to :func:`procworks.operations.new_revision`, which
    refuses a second open revision of the same version (``LC.open-revision``,
    422) -- the rule lives in the operation, the boundary only supplies what
    the store knows.

    The released schema itself and the first version of its family are saved
    again (content unchanged) in the same unit of work. That makes two
    concurrent revision requests collide -- also on two sibling versions of
    one family: the conditional save lets one through, the other is
    repeated, now sees the first one's draft and is refused with
    ``LC.open-revision``. Without it both would check "no open revision yet"
    and create one each -- their drafts get different ids, so nothing else
    would collide.

    The new revision is recorded with the acting login (``SCHEMA_REVISED``,
    :func:`api._record_model_event`).
    """

    schema = api._get_or_404(schema_id)
    api._persist_schema(schema)  # claim the released schema for this unit
    stored = api._claim_family(schema)
    draft = api._commit_or_422(
        lambda: ops.new_revision(schema, new_schema_id=req.new_schema_id, existing=stored)
    )
    api._record_model_event(EventType.SCHEMA_REVISED, draft, principal, source=schema)
    return draft


def _start_values(
    instance: ProcessInstance, target: ProcessSchema, data_mapping: dict[str, object]
) -> dict[str, object] | None:
    """Start values a single-instance migration may actually apply.

    Same rules as the bulk migration, so one instance and many move alike:

    * **Checked first (D3, 422):** every key must be an element of the target
      (``D3.unknown-element``) and its value must fit the element's type
      (``D3.wrong-type``, which includes a non-finite FLOAT). Before, unknown
      keys and mistyped values were stored in the instance unchecked.
    * **Then the masks (U4, 422):** a start value is a value set directly, so
      it passes the input checks of every mask that enters its element in the
      target (:func:`procworks.validator.element_value_findings`) -- exactly
      like ``PUT …/data``. Whoever sends it: supervision overrides who may
      act, never what a value must look like.
    * **Gaps only:** of the valid values, only those the instance still lacks
      as mandatory input of the target are used (:func:`procworks.api._mapping_for`).
      A migration never overwrites recorded data -- changing a value is a data
      correction with reason and audit entry (``PUT …/data``), not a side
      effect of moving the instance.

    :param instance: the instance to move.
    :param target: the schema it would move onto.
    :param data_mapping: the start values sent with the request.
    :returns: the values to apply, or ``None`` when none is needed.
    :raises HTTPException: 422 with the D3 findings when a key or type is
        wrong, else with the U4 findings when a value breaks a mask rule.
    """

    _check_start_values(target, data_mapping)
    return api._mapping_for(instance, target, data_mapping)


def _check_start_values(target: ProcessSchema, data_mapping: dict[str, object]) -> None:
    """Refuse start values that are no valid values of the target (D3, then U4).

    Shared by the single and the bulk migration and their dry runs. Checked
    are all values sent, not only those a case ends up using -- a malformed
    request is refused whoever sends it and whatever it would change.

    :param target: the schema the values are meant for.
    :param data_mapping: the start values sent with the request.
    :raises HTTPException: 422 with the D3 findings (unknown element, wrong
        type); if there are none, 422 with the U4 findings of every mask that
        enters one of the elements in the target.
    """

    type_findings = listed_findings(api._validate_data_values(target, data_mapping))
    if type_findings:
        raise api._findings_422(type_findings)
    mask_findings = element_value_findings(target, data_mapping)
    if mask_findings:
        raise api._findings_422(mask_findings)


@router.post(
    "/instances/{instance_id}/migration-check",
    response_model=MigrationReport,
    dependencies=[_run],
)
def post_migration_check(
    instance_id: str, req: MigrateRequest, principal: Principal = Depends(get_principal)
) -> MigrationReport:
    """Dry-run check whether one instance could move onto ``target_schema_id``.

    A limited operator sees only instances it is involved in; any other is 404
    like a missing one (the involvement rule of :func:`_is_involved`). The
    start values are checked and narrowed exactly like in :func:`post_migrate`,
    so the dry run predicts what the real move does -- including the gate
    (:func:`procworks.api._authorize_migration`): a target the caller may not
    choose is reported as the single finding ``M0.not-offered`` (nothing else
    about that target is assessed), and ``reason_required`` says whether the
    migration itself will ask for a reason. The dry run never asks for one.
    ``direction`` is the direction of the move in the lineage.
    """

    instance = api._readable_instance_or_404(instance_id, principal)
    source = api._get_or_404(instance.schema_id)
    target = api._get_or_404(req.target_schema_id)
    mapping = _start_values(instance, target, req.data_mapping)
    grant = api._authorize_migration(
        principal, instance, target, req.reason, start_values=mapping
    )
    if grant.refusal is not None:
        return MigrationReport(
            migratable=False, findings=[grant.refusal], direction=grant.direction
        )
    findings = migration.check_migration(
        instance,
        source,
        target,
        resolver=api._resolver,
        data_mapping=mapping,
    )
    return MigrationReport(
        migratable=not findings,
        findings=findings,
        direction=grant.direction,
        reason_required=grant.reason_required,
    )


@router.post("/instances/{instance_id}/migrate", response_model=ProcessInstance)
def post_migrate(
    instance_id: str,
    req: MigrateRequest,
    principal: Principal = Depends(require_role("operator", "modeler", "admin")),
) -> ProcessInstance:
    """Migrate one instance onto another revision (M1-M5 via the core).

    Who may choose which target decides the gate
    (:func:`procworks.api._authorize_migration`, enforced by
    :func:`procworks.api._migrate_and_record`):

    * Operators may migrate -- the instance view offers it to them -- but only
      **forward onto the revision the server offers**, and a limited operator
      only an instance it is involved in (a foreign one is 404 like a missing
      one). Any other target is 403 ``M0.not-offered``.
    * An *older* revision (the way back when a revision was released by
      mistake), a sibling or a schema of another process is a supervision
      act: modeller/administrator only, with a mandatory ``reason`` (422
      ``REQ.reason-required``, ``what`` ``migration``). M1-M5 judge the target
      by its content, not its version number, so the executed region is
      preserved either way.

    Start values follow the rules of the bulk migration
    (:func:`_start_values`): checked first, then used only to fill gaps.
    """

    instance = api._readable_instance_or_404(instance_id, principal)
    target = api._get_or_404(req.target_schema_id)
    mapping = _start_values(instance, target, req.data_mapping)
    grant = api._authorize_migration(
        principal, instance, target, req.reason, start_values=mapping
    )
    return api._migrate_and_record(instance, target, mapping, principal, grant)


@router.get(
    "/schemas/{schema_id}/migration-report",
    response_model=MigrationAssistantReport,
    dependencies=[_read],
)
def get_migration_report(
    schema_id: str, principal: Principal = Depends(get_principal)
) -> MigrationAssistantReport:
    """Which running instances of earlier revisions could move to this one?

    Read-only. For a draft target every candidate reports M1 (not released) --
    the assistant is meant for released revisions, but the answer stays honest.
    A limited operator sees only the instances it is involved in. A candidate
    the caller may not move onto this target (the gate,
    :func:`procworks.api._authorize_migration`) reports exactly that
    (``M0.not-offered``) and asks for no start values. The findings of a
    candidate are shortened when there are many over all candidates
    (:func:`procworks.migration.findings_per_case`); ``migratable`` and
    ``missing_data`` never are.
    """

    target = api._get_or_404(schema_id)
    schemas = api._stored_schemas()
    absent = api._current_absent_agents()
    visible = api._visible_migration_candidates(target, principal)
    limit = migration.findings_per_case(len(visible))
    candidates = []
    for inst in visible:
        grant = api._authorize_migration(principal, inst, target, None, schemas=schemas)
        findings, missing = api._assess(inst, target, None, limit)
        if grant.refusal is not None:
            # Not this caller's move to make: say only that, ask for nothing.
            findings, missing = [grant.refusal], []
        candidates.append(
            MigrationCandidate(
                instance_id=inst.id,
                schema_id=inst.schema_id,
                schema_version=inst.schema_version,
                migratable=not findings,
                findings=findings,
                missing_data=missing,
                start_values=api._start_value_standing(
                    principal, inst, target, missing, absent
                ),
                started_at=inst.started_at,
            )
        )
    return MigrationAssistantReport(
        target_schema_id=target.id, target_version=target.version, candidates=candidates
    )


class _PlannedMove(NamedTuple):
    """One instance the bulk run decided to move (first pass), not yet moved."""

    #: The instance as loaded for the run.
    instance: ProcessInstance
    #: The start values it takes from the shared ones, or ``None``.
    mapping: dict[str, object] | None
    #: The gate's decision for this instance.
    grant: api.MigrationGrant


def _readable_on_target(
    instance_id: str, target: ProcessSchema, principal: Principal
) -> ProcessInstance | None:
    """The instance ``instance_id`` if it runs on ``target`` and the caller may read it.

    Lets the bulk assistant report "already on this version" with the same
    code as the single migration. An instance the caller may not read stays
    "not a candidate" -- the answer must not reveal that it exists.

    :param instance_id: an id from the bulk request.
    :param target: the migration target.
    :param principal: the caller.
    :returns: the instance, or ``None`` (missing, elsewhere, or unreadable).
    """

    try:
        instance = api._readable_instance_or_404(instance_id, principal)
    except api.InstanceNotFound:
        return None
    return instance if instance.schema_id == target.id else None


@router.post(
    "/schemas/{schema_id}/migrate-instances",
    response_model=BulkMigrateReport,
)
def post_migrate_instances(
    schema_id: str,
    req: BulkMigrateRequest,
    principal: Principal = Depends(require_role("operator", "modeler", "admin")),
) -> BulkMigrateReport:
    """Bulk migration onto ``schema_id`` -- a dry run unless ``execute`` is set.

    Every instance goes through the same core check and the same
    :func:`_migrate_and_record` as the single endpoint; there is no bulk
    shortcut. Instances are handled one by one, each atomically: a refused one
    stays exactly as it was, the others still move (partial success is
    reported per instance). Start values are type-checked against the target
    first (D3); a type error rejects the whole request before anything moves.
    Requested ids that are not candidates are reported as not migrated --
    for a limited operator that includes every instance it is not involved in
    -- the answer is the same as for an id that does not exist.
    An id named more than once counts once: the instance is handled one time
    and reported one time, with what really happened to it, at the place of
    its first mention.

    Every candidate passes the same gate as the single migration
    (:func:`procworks.api._authorize_migration`). A candidate the caller may
    not move onto this target is reported as not migrated with
    ``M0.not-offered``; the others still move. The run works in two passes:
    first every instance is assessed and nothing is written, then the
    migratable ones move. A missing reason (422 ``REQ.reason-required``,
    ``what`` ``migration``) for an instance that would move therefore refuses
    the whole request **before anything moved** -- a refusal raised later
    would leave the instances moved so far migrated.

    Many findings over all instances are shortened per instance, as in the
    report (:func:`procworks.migration.findings_per_case`).
    """

    target = api._get_or_404(schema_id)
    _check_start_values(target, req.data_mapping)
    schemas = api._stored_schemas()
    candidates = {i.id: i for i in api._visible_migration_candidates(target, principal)}
    # Each instance once, in the order of its first mention: assessed twice, it
    # would be moved twice from the same stored state.
    wanted = list(
        dict.fromkeys(req.instance_ids if req.instance_ids is not None else candidates)
    )
    limit = migration.findings_per_case(len(wanted))
    # First pass: decide for every requested instance, write nothing.
    results: list[BulkMigrateResult] = []
    moves: dict[int, _PlannedMove] = {}
    for iid in wanted:
        inst = candidates.get(iid)
        if inst is None and (on_target := _readable_on_target(iid, target, principal)):
            # Already on the target: its own reason, the same as the single
            # migration gives -- only for an instance the caller may read.
            results.append(
                BulkMigrateResult(
                    instance_id=iid,
                    migrated=False,
                    findings=migration.already_on_target(on_target, target),
                )
            )
            continue
        if inst is None:
            results.append(
                BulkMigrateResult(
                    instance_id=iid,
                    migrated=False,
                    findings=[
                        ValidationFinding(
                            rule="M0",
                            message=(
                                f"instance '{iid}' is not a running instance of an "
                                f"earlier revision of '{target.id}'"
                            ),
                            code="M0.not-candidate",
                        )
                    ],
                )
            )
            continue
        mapping = api._mapping_for(inst, target, req.data_mapping)
        grant = api._authorize_migration(
            principal, inst, target, req.reason, start_values=mapping, schemas=schemas
        )
        if grant.refusal is not None:
            results.append(
                BulkMigrateResult(instance_id=iid, migrated=False, findings=[grant.refusal])
            )
            continue
        findings, _ = api._assess(inst, target, mapping, limit)
        if not findings and req.execute:
            moves[len(results)] = _PlannedMove(inst, mapping, grant)
        results.append(BulkMigrateResult(instance_id=iid, migrated=False, findings=findings))
    # A supervision act without its reason refuses the request as a whole,
    # while nothing has been written yet.
    for move in moves.values():
        api._require_migration_grant(move.grant)
    # Second pass: move what passed, each instance atomically.
    for index, move in moves.items():
        try:
            api._migrate_and_record(move.instance, target, move.mapping, principal, move.grant)
        except HTTPException as exc:
            # A race with a concurrent change: report it, keep going.
            detail: dict[str, object] = exc.detail if isinstance(exc.detail, dict) else {}
            raw = detail.get("findings", [])
            if not isinstance(raw, list):
                raw = []
            results[index] = BulkMigrateResult(
                instance_id=move.instance.id,
                migrated=False,
                findings=[ValidationFinding(**f) for f in raw],
            )
            continue
        results[index] = BulkMigrateResult(
            instance_id=move.instance.id, migrated=True, findings=[]
        )
    return BulkMigrateReport(
        target_schema_id=target.id, executed=req.execute, results=results
    )


@router.get(
    "/instances/{instance_id}/migration-target",
    response_model=MigrationTarget,
    dependencies=[_read],
)
def get_migration_target(
    instance_id: str, principal: Principal = Depends(get_principal)
) -> MigrationTarget:
    """The newest released revision this instance's schema has (if any)."""

    inst = api._readable_instance_or_404(instance_id, principal)
    schemas = [s for sid in api._store.list_ids() if (s := api._store.get(sid)) is not None]
    best = migration.latest_successor(inst.schema_id, schemas)
    if best is None:
        return MigrationTarget()
    return MigrationTarget(schema_id=best.id, version=best.version, name=best.name)
