/* One committed static image per backend. SPI and observation results are
 * owned by the caller. Only copied definitions and selectors enter the image. */
#include "postgres.h"
#include "access/xact.h"
#include "executor/spi.h"
#include "miscadmin.h"
#include "portability/instr_time.h"
#include "utils/builtins.h"
#include "utils/memutils.h"
#include "repair_internal.h"
#include "semantic_commit.h"
#include "semantic_nodes.h"
#include "frozen_graph_runtime.h"

#define CACHE_LIMIT ((Size)64 * 1024 * 1024)

typedef struct StaticSection
{
    struct StaticSection *next;
    unsigned slot;
    Oid relid;
    char *value;
} StaticSection;

struct FrozenGraphRuntime
{
    MemoryContext context;
    Oid database;
    char *identity;
    bool selectors_ready;
    StaticSection *sections;
    FrozenSvnSet *rules;
};

static FrozenGraphRuntime *resident;
static FrozenGraphRuntime *pending;
static bool registered;
static unsigned evictions;

static const char *identity_fields =
    "jsonb_build_array(1,g.id,g.start_xid::text,g.owner,g.backend,g.backend_start,"
    "s.xmin::text,r.tableoid::bigint,r.revision,r.format_version,t.id,t.generation)::text,"
    "r.revision::text,s.xmin,r.xmin";
static const char *identity_from =
    " FROM branchlab_g0.graphs g JOIN branchlab_g0.semantic_graphs s ON s.graph=g.id "
    "JOIN branchlab_g0.frozen_graph_revisions r ON r.graph=g.id AND r.format_version=1 "
    "JOIN branchlab_g0.transaction_generations v ON v.graph=g.id AND v.state='ACTIVE' "
    "JOIN branchlab_g0.logical_transactions t ON t.id=v.transaction_id AND t.active_graph=g.id AND t.generation=v.generation "
    "WHERE g.id=$1->>'graph' AND g.sealed AND g.execution_mode='staged' "
    "AND g.owner=session_user AND g.backend=pg_backend_pid() "
    "AND g.backend_start=(SELECT backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()) "
    "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.commit_receipts c WHERE c.transaction_id=t.id)";

static double
elapsed(instr_time start)
{
    instr_time end;

    INSTR_TIME_SET_CURRENT(end);
    INSTR_TIME_SUBTRACT(end,start);
    return INSTR_TIME_GET_MILLISEC(end);
}

static void
discard(FrozenGraphRuntime **entry)
{
    if (*entry)
    {
        MemoryContextDelete((*entry)->context);
        *entry=NULL;
    }
}

static void
transaction_end(XactEvent event, void *arg)
{
    if (event==XACT_EVENT_COMMIT)
    {
        if (pending)
        {
            if (resident)
                evictions++;
            discard(&resident);
            resident=pending;
            pending=NULL;
        }
    }
    else if (event==XACT_EVENT_ABORT || event==XACT_EVENT_PREPARE ||
             event==XACT_EVENT_PARALLEL_ABORT)
        discard(&pending);
}

void
bl_frozen_invalidate(void)
{
    if (resident || pending)
        evictions++;
    discard(&resident);
    discard(&pending);
}

static char *
read_identity(Jsonb *source, bool lock, const char **revision, bool *uncommitted)
{
    Oid type=JSONBOID;
    Datum param=JsonbPGetDatum(source);
    bool isnull;
    Datum xmin;
    char *key;

    if (SPI_execute_with_args(psprintf("SELECT %s%s%s",identity_fields,identity_from,
        lock ? " FOR SHARE OF r" : ""),1,&type,&param,NULL,!lock,0)<0)
        elog(ERROR,"could not read frozen graph revision");
    if (SPI_processed==0)
        return NULL;
    if (SPI_processed!=1)
        elog(ERROR,"ambiguous frozen graph revision");
    key=bl_repair_cell(0,1);
    *revision=bl_repair_cell(0,2);
    xmin=SPI_getbinval(SPI_tuptable->vals[0],SPI_tuptable->tupdesc,4,&isnull);
    *uncommitted=isnull || TransactionIdIsCurrentTransactionId(DatumGetTransactionId(xmin));
    xmin=SPI_getbinval(SPI_tuptable->vals[0],SPI_tuptable->tupdesc,3,&isnull);
    *uncommitted|=isnull || TransactionIdIsCurrentTransactionId(DatumGetTransactionId(xmin));
    return key;
}

void
bl_frozen_prepare(Jsonb *source, bool final, bool need_selectors, FrozenUse *use)
{
    char *identity;
    bool uncommitted=false;
    instr_time start;
#ifndef BRANCHLAB_FROZEN_REFERENCE
    FrozenGraphRuntime *match;
    MemoryContext context, previous;
    char *audit;
#endif

    use->state="FALLBACK";
    use->reason="no_committed_active_revision";
    INSTR_TIME_SET_CURRENT(start);
    if (strcmp(bl_repair_one("SELECT to_regclass('branchlab_g0.frozen_graph_revisions') IS NOT NULL",source),"t"))
        return;
    identity=read_identity(source,false,&use->revision,&uncommitted);
    if (final)
    {
        const char *revision=NULL;
        bool lock_uncommitted=false;
        char *locked=read_identity(source,true,&revision,&lock_uncommitted);

        if ((!identity)!=(!locked) || (identity && strcmp(identity,locked)))
            ereport(ERROR,(errcode(ERRCODE_T_R_SERIALIZATION_FAILURE),
                          errmsg("frozen graph revision changed during final preflight")));
        uncommitted|=lock_uncommitted;
    }
    use->revision_ms=elapsed(start);
    if (!identity || uncommitted || IsSubTransaction())
        return;
#ifdef BRANCHLAB_FROZEN_REFERENCE
    use->reason="reference_build";
    return;
#else
    match=pending && pending->database==MyDatabaseId && !strcmp(pending->identity,identity) &&
          (!need_selectors || pending->selectors_ready) ? pending : resident;
    if (match && match->database==MyDatabaseId && !strcmp(match->identity,identity) &&
        (!need_selectors || match->selectors_ready))
    {
        use->entry=match;
        use->state="HIT";
        use->reason=NULL;
#ifdef BRANCHLAB_FROZEN_COMPARE
        use->audits++;
        use->audit_details=bl_check_frozen_authority(source);
#endif
        return;
    }
    INSTR_TIME_SET_CURRENT(start);
    audit=bl_check_frozen_authority(source);
    use->audits++;
    if (!registered)
    {
        RegisterXactCallback(transaction_end,NULL);
        registered=true;
    }
    discard(&pending);
    context=AllocSetContextCreate(TopMemoryContext,"BranchLab frozen graph",ALLOCSET_DEFAULT_SIZES);
    previous=MemoryContextSwitchTo(context);
    pending=palloc0(sizeof(*pending));
    pending->context=context;
    pending->database=MyDatabaseId;
    pending->identity=pstrdup(identity);
    /* Build ASTs directly from the definitions verified by the full audit. */
    pending->rules=bl_compile_frozen_svns(source,&use->compiles);
    MemoryContextSwitchTo(previous);
    if (MemoryContextMemAllocated(context,true)>CACHE_LIMIT)
        elog(ERROR,"frozen graph runtime exceeds 64 MiB");
    use->entry=pending;
    use->state="MISS";
    use->reason=NULL;
    use->build_ms=elapsed(start);
    use->audit_details=audit;
#endif
}

void
bl_frozen_check_final(Jsonb *source, const FrozenUse *use)
{
    if (use->revision)
    {
        const char *revision=NULL;
        bool uncommitted=false;
        const char *identity=read_identity(source,false,&revision,&uncommitted);

        if (!identity || strcmp(revision,use->revision) ||
            (use->entry && (uncommitted || strcmp(identity,use->entry->identity))))
            elog(ERROR,"final frozen graph witness revision mismatch");
    }
}

const char *
bl_frozen_static(FrozenUse *use, unsigned slot, Oid relid, const char *value)
{
    StaticSection *section;
    MemoryContext previous;

    if (!use || !use->entry)
        return value;
    for (section=use->entry->sections;section;section=section->next)
        if (section->slot==slot && section->relid==relid)
            return section->value;
    if (!value)
        return NULL;
    if (use->entry!=pending || use->entry->selectors_ready)
        elog(ERROR,"missing frozen static section");
    previous=MemoryContextSwitchTo(pending->context);
    section=palloc(sizeof(*section));
    section->slot=slot;
    section->relid=relid;
    section->value=pstrdup(value);
    section->next=pending->sections;
    pending->sections=section;
    MemoryContextSwitchTo(previous);
    if (MemoryContextMemAllocated(pending->context,true)>CACHE_LIMIT)
        elog(ERROR,"frozen graph runtime exceeds 64 MiB");
    return value;
}

void
bl_frozen_finish_selectors(FrozenUse *use)
{
    if (use->entry && use->entry==pending)
        pending->selectors_ready=true;
}

char *
bl_frozen_evaluate(FrozenUse *use, int64 id, Jsonb *request)
{
    char *result;
    char *copy;
    MemoryContext scratch, caller;

    if (!use || !use->entry)
    {
        if (use)
            use->compiles++;
        return bl_semantic_evaluate_current(request);
    }
    use->evaluations++;
    scratch=AllocSetContextCreate(CurrentMemoryContext,"BranchLab SVN frame",ALLOCSET_SMALL_SIZES);
    caller=MemoryContextSwitchTo(scratch);
    result=bl_eval_frozen_svn(use->entry->rules,id,request);
    MemoryContextSwitchTo(caller);
    copy=pstrdup(result);
    MemoryContextDelete(scratch);
#ifdef BRANCHLAB_FROZEN_COMPARE
    use->compiles++;
    if (strcmp(copy,bl_semantic_evaluate_current(request)))
        elog(ERROR,"frozen SVN evaluation differs from reference");
#endif
    return copy;
}

char *
bl_frozen_metrics(const FrozenUse *use)
{
    return psprintf("{\"cache_state\":\"%s\",\"cache_miss_reason\":%s,\"static_revision\":%s,"
        "\"capability\":%s,\"cache_bytes\":%zu,\"revision_check_ms\":%.6f,\"static_build_ms\":%.6f,"
        "\"authority_audit_count\":%d,\"svn_compile_count\":%d,\"selector_build_count\":%d,"
        "\"compiled_eval_count\":%d,\"cache_evictions\":%u}",
        use->state,use->reason ? psprintf("\"%s\"",use->reason) : "null",
        use->revision ? psprintf("\"%s\"",use->revision) : "null",
        use->entry ? (use->entry->selectors_ready ? "\"FULL_AUTHORITY+INCREMENTAL_PLAN\"" : "\"FULL_AUTHORITY\"") : "null",
        use->entry ? MemoryContextMemAllocated(use->entry->context,true) : (Size)0,
        use->revision_ms,use->build_ms,use->audits,use->compiles,use->selectors,use->evaluations,evictions);
}
