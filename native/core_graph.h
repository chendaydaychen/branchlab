#ifndef BRANCHLAB_CORE_GRAPH_H
#define BRANCHLAB_CORE_GRAPH_H
#include "postgres.h"
#include "utils/jsonb.h"
extern bool bl_core_operation(const char *op);
/* Existing entry point owns/locks the logical graph before dispatch. */
extern char *bl_core_call(const char *op,Jsonb *p);
/* Also called by internal mask dispatchers: freezes cannot be bypassed. */
extern void bl_core_require_mutable(Jsonb *p);
#endif
