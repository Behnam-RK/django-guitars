# Architecture Decision Records

Decisions that were hard to reverse and are surprising without context, recorded
at the moment they were made. Not a running log of every choice — only the ones
where the "why" would otherwise have to be reconstructed from git archaeology.

New ADR? Start from [`template.md`](template.md).

| ADR | Decision |
| --- | --- |
| [`0001`](0001-swappable-tenant-model.md) | why `GuitarModel` owns a swappable tenant FK, and what that costs |
| [`0002`](0002-force-rls-by-default.md) | why `FORCE ROW LEVEL SECURITY` is the default |
| [`0003`](0003-mti-owner-join-policy.md) | why MTI children get their own policy; includes the "RLS with no policy is default-DENY" finding |
| [`0004`](0004-unscoped-base-manager.md) | why `base_manager_name` is left unset, with the evidence |
| [`0005`](0005-trigger-based-tenant-autofill.md) | Tenant autofill is a `BEFORE INSERT` trigger, not the `pre_save` receiver, which stays as diagnostics — covering `bulk_create`, multi-row `INSERT`, `INSERT … SELECT` and raw SQL, and putting enforcement out of `DisableSignals`' reach (2.1.0) |
| [`0006`](0006-inline-generated-migration-sql.md) | why generated migrations carry enforcement SQL literally instead of referencing `guitars.sql` by name |
| [`0007`](0007-identifier-quoting-and-schema-qualification.md) | why every generated identifier is quoted/validated, and how schema-qualified `db_table` is supported |
| [`0008`](0008-unscoped-queryset-allow-list.md) | why the unscoped-queryset guard is an allow-list, and why `Manager.raw()` is denied unscoped |
| [`0009`](0009-relocated-owner-table-autofill.md) | why a tenant autofill trigger moves onto the MTI ancestor owning its column, what the shared trigger makes every descendant agree on, and why stamping the untenanted ancestor's own inserts is accepted (2.1.1) |
| [`0010`](0010-autofill-body-comparison.md) | why `audittenancy` compares an autofill function's *body* whitespace-collapsed against the kit's template, instead of recording a digest at generation time (2.2.0) |
| [`0011`](0011-owner-side-soft-delete-ownership.md) | why soft-delete ownership is a `ForeignKey` subclass rather than a model attribute, and why the last-owner guard is emitted unconditionally (2.3.0) |
| [`0012`](0012-cross-owner-last-owner-guard.md) | why the last-owner guard carries one arm per owning column across the whole registry, and why that is not a statement-level trigger (2.4.0) |
| [`0013`](0013-cross-app-migration-dependency-edges.md) | why a generated migration now depends on what its rules name, why the edge points at the creating migration rather than the app leaf, and why `--check` fails on a missing one (2.5.0) |
| [`0014`](0014-statement-level-owned-sweep.md) | why each owned rule is now paired with a statement-level trigger, why that is additive rather than a replacement, and why the repair command exists beside it (2.6.0) |
| [`0015`](0015-refuse-soft-deletable-mti-orphans.md) | why a model declaring `_deleted_at` under a plain MTI ancestor is refused rather than supported, and why the refusal is an error (2.7.0) |
| [`0016`](0016-generic-relation-collection-scope.md) | why `hard_delete()` takes a generic child wherever the row it points at is going, rather than matching what Phase 1's `Collector` archived (2.7.0) |
| [`0017`](0017-e003-names-the-declaring-model.md) | why `guitars.E003` reports only the model where `_deleted_at` meets a plain MTI parent while the generator refuses its descendants too (2.7.0) |
| [`0018`](0018-self-referential-cascade-trigger.md) | why a self-referential `CASCADE` key now takes a statement-level trigger where every other cascade takes a rule, why multi-table cycles stay refused, and why the trigger fires on every `UPDATE` (2.8.0) |
| [`0019`](0019-migration-lifecycle-objects.md) | why a rename carries coverage forward with every prior name, why retirement needs positive evidence, and why `RetireEnforcement` drops only what this kit mints (2.9.0) |
| [`0020`](0020-proxy-models-are-not-mti-children.md) | why a proxy is guarded in three places rather than one, why a relation is keyed on the concrete model, and why the orphaned record is named rather than retired (2.9.1) |
| [`0021`](0021-retirement-ordered-against-its-create.md) | why a cascade retirement now carries an edge to the migration that created the rule it drops, why the scan records that node rather than resolving it, and why `--check` names a history already written (2.10.0) |
| [`0022`](0022-router-gated-enforcement.md) | why the generator now asks the database router which models its PostgreSQL DDL applies to, why `allow_migrate_model` rather than `db_for_write`, and why three registry walks are deliberately left ungated (2.11.0) |
| [`0023`](0023-cascade-stamps-its-parents-timestamp.md) | why a cascade now copies its parent's `_deleted_at` instead of calling `NOW()`, why it skips a child already archived, and why the frozen public constants keep the old body (2.11.0) |
| [`0024`](0024-inverse-cascade-revive-rules.md) | why reviving a parent now revives the children that archive took, why the archive timestamp is the provenance test, why the inverse is a statement trigger rather than a second rule, and why the owned and self-referential families stay archive-only (2.11.0) |
| [`0025`](0025-joined-cascade-rule.md) | why a cascade key declared on an MTI descendant now takes a rule that stamps the ancestor through the descendant's parent link, why it reuses the cascade family rather than adding one, and why a descendant cascading to its own root is refused (2.12.0) |
| [`0026`](0026-soft-delete-and-delete-fast-path.md) | why `.delete()` now takes rule-rewritten `DELETE`s by key where nothing is lost, why `soft_delete()` exists beside it for the cases `.delete()` must decline, and why a parity test rather than a proof guards the claim (2.14.0) |
| [`0027`](0027-guc-cache-is-distrusted-not-keyed.md) | why the GUC cache drops the savepoint ids from its key and is distrusted after any transaction-ending statement instead, and why that scan is linear (2.11.1) |
| [`0028`](0028-n-plus-one-guard-in-the-suite.md) | why every test runs under a repeated-lazy-load guard, and why the collector's own variants opt out by name rather than by allow-list |
| [`0029`](0029-retiring-a-deleted-childs-revive-trigger.md) | why every trigger is retired with its key, why a deleted child is read off the migration graph, and why every retirement says `IF EXISTS` (2.13.0) |
| [`0030`](0030-queryset-hard-delete-refuses-what-delete-refuses.md) | why queryset `hard_delete()` refuses a slice, a combined queryset, `distinct(*fields)` and `values()` in both forms, including shapes that did no harm before (2.14.3) |
| [`0031`](0031-hard-delete-resolves-its-alias-as-delete-does.md) | why `hard_delete()` resolves its database as the `delete()` its Phase 1 calls does, the router first, and why Phase 1 still asks the router again (2.14.3) |
| [`0032`](0032-hard-delete-removes-everything-it-collected.md) | why `hard_delete()` rolls back when a `DELETE` removes fewer rows than it collected, where it counts, and why the error names no cause (2.15.0) |
| [`0033`](0033-one-revive-trigger-per-owner.md) | why every cascade key's revive is one arm of one trigger per owner table, behind one early exit, and why that quiets a dropped child's broken arm (2.16.0) |
| [`0034`](0034-refuse-an-own-primary-key-beside-the-parent-link.md) | why an MTI child's own primary key beside its parent link is refused with `guitars.E005` rather than fixed at the eight sites that join on it, tenant policy among them (2.17.0) |
| [`0035`](0035-cascade-keys-through-to-field.md) | why a cascade key through `to_field` matches on that column while pairing stays on the pk, and the one sub-shape refused (2.17.0) |
| [`0036`](0036-order-a-rename-after-the-enforcement-it-vacates.md) | why a fresh rename or drop of a table is ordered after the enforcement migrations of other apps naming it, by an edge on the new migration rather than a rewrite of the old (2.18.0) |
| [`0037`](0037-a-model-moved-between-apps-is-a-rename.md) | why a model moved between apps is read as a rename off its database-side operation, never overwrites what the destination filed, and is followed to the end of its chain after the walk (2.18.0) |
| [`0038`](0038-updated-at-is-a-row-trigger.md) | why `_updated_at` is a `BEFORE ROW` trigger assigning `NEW`, with no depth guard and under a new function name, instead of a statement trigger re-`UPDATE`-ing every row (2.19.0) |
| [`0039`](0039-cascade-arms-in-the-owner-trigger.md) | why the cascade is an arm of the owner's trigger and the owned rule is retired, what a plpgsql arm gives up that a rule recorded, and why the trigger is renamed `soft_delete_cascade_on_*` (2.19.0) |
| [`0040`](0040-parent-updated-at-skips-a-stamped-ancestor.md) | why the MTI parent `_updated_at` follow-up skips an ancestor this transaction already stamped, replaces its function body in place, and keeps its depth guard (2.19.1) |
| [`0041`](0041-cascade-cycles-are-arms.md) | why a cycle of cascade keys is enforced as arms, with one stamp round the loop and a revive that travels up it, while an owned cycle stays refused (2.20.0) |
| [`0042`](0042-the-self-key-is-an-arm-of-the-owner-trigger.md) | why a self-referential key is an arm of the owner's trigger, with the parent's stamp and a revive, its own trigger retired and the primary-key-rewrite refusal merged (2.20.0) |
| [`0043`](0043-the-scan-replays-the-migration-graph.md) | why the scan replays migrations in `migrate`'s order with their table events, so a drop, a rename and a model moved back are read as they ran, and the `live_tables` guard goes (2.21.0) |
| [`0044`](0044-a-child-arriving-under-an-archived-parent-takes-its-stamp.md) | why a child created or re-pointed under an archived parent takes its stamp, through a `FOR SHARE` guard on the child that waits for the archive, rather than a lock in the arm, and what stays out of reach (2.22.0) |
| [`0045`](0045-a-statement-outside-a-transaction-brings-its-own.md) | why `GUITARS_TRANSACTION_POOLING` runs a statement outside a transaction in one of its own, clears every declared dimension, asks the driver rather than Django, and re-runs what refuses a transaction (2.23.0) |
