#ifndef BRANCHLAB_CORE_GRAPH_H
#define BRANCHLAB_CORE_GRAPH_H
#include "postgres.h"
#include "utils/jsonb.h"
extern bool bl_core_operation(const char *op);
/* Existing entry point owns/locks the logical graph before dispatch. */
extern char *bl_core_call(const char *op,Jsonb *p);
/* Also called by internal mask dispatchers: freezes cannot be bypassed. */
extern void bl_core_require_mutable(Jsonb *p);
/* Same bounded historical-Data input contract, without materializing routes. */
extern void bl_core_validate_data_ids(Jsonb *p);
extern void bl_core_validate_history(Jsonb *p);
/* Internal finalization path, after the same call has validated PWS history. */
extern void bl_core_validate_frozen_authority(Jsonb *p, double *records_ms, double *positions_ms);
#endif
