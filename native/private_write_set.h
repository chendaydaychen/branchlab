#ifndef BRANCHLAB_PRIVATE_WRITE_SET_H
#define BRANCHLAB_PRIVATE_WRITE_SET_H
#include "postgres.h"
#include "utils/jsonb.h"
#include "executor/spi.h"
extern bool bl_reuse_history_plans;
extern bool bl_reuse_graph_plans;
extern void bl_run_graph_plan(SPIPlanPtr *slot,const char *sql,Oid type,Datum value,bool latest);
extern bool bl_pws_is_staged(Jsonb *p);
extern void bl_pws_keys(Jsonb *p,const char *allowed);
extern void bl_pws_validate_target(const char *oid);
extern bool bl_pws_has_table(Jsonb *p,Oid oid);
extern char *bl_pws_normalize(Jsonb *p,const char *name,const char *oid);
extern char *bl_pws_overlay(Jsonb *p,const char *oid,const char *external,bool writing);
extern char *bl_pws_add(Jsonb *p,const char *node,const char *oid,const char *row,const char *pk,const char *snapshot,const char *visible);
extern char *bl_pws_get(Jsonb *p);
extern void bl_pws_validate_history(Jsonb *p);
extern char *bl_pws_write_observations(Jsonb *p);
#endif
