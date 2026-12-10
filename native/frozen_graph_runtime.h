#ifndef BRANCHLAB_FROZEN_GRAPH_RUNTIME_H
#define BRANCHLAB_FROZEN_GRAPH_RUNTIME_H

#include "utils/jsonb.h"

typedef struct FrozenGraphRuntime FrozenGraphRuntime;
typedef struct FrozenUse
{
    FrozenGraphRuntime *entry;
    const char *state, *reason, *revision;
    const char *audit_details;
    double revision_ms, build_ms;
    int audits, compiles, selectors, evaluations;
} FrozenUse;

extern void bl_frozen_prepare(Jsonb *source, bool final, bool need_selectors, FrozenUse *use);
extern void bl_frozen_check_final(Jsonb *source, const FrozenUse *use);
extern const char *bl_frozen_static(FrozenUse *use, unsigned slot, Oid relid, const char *value);
extern void bl_frozen_finish_selectors(FrozenUse *use);
extern char *bl_frozen_evaluate(FrozenUse *use, int64 id, Jsonb *request);
extern char *bl_frozen_metrics(const FrozenUse *use);
extern void bl_frozen_invalidate(void);

#endif
