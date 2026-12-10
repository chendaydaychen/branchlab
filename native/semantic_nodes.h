#ifndef BRANCHLAB_SEMANTIC_NODES_H
#define BRANCHLAB_SEMANTIC_NODES_H
#include "postgres.h"
#include "utils/jsonb.h"
typedef struct FrozenSvnSet FrozenSvnSet;
extern FrozenSvnSet *bl_compile_frozen_svns(Jsonb *p, int *compiled_count);
extern char *bl_eval_frozen_svn(const FrozenSvnSet *set, int64 id, Jsonb *p);
extern bool bl_semantic_operation(const char *op);
/* Existing entry point verifies graph ownership and holds the graph row lock. */
extern char *bl_semantic_call(const char *op,Jsonb *payload);
/* Internal trusted current frame; not an externally exposed operation. */
extern char *bl_semantic_evaluate_current(Jsonb *payload);
#endif
