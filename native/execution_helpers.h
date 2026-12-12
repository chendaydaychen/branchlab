#ifndef BRANCHLAB_EXECUTION_HELPERS_H
#define BRANCHLAB_EXECUTION_HELPERS_H
#include "postgres.h"
#include "utils/jsonb.h"

/* Returns a checked predicate using the business alias t. */
extern char *bl_point_predicate(Jsonb *p, const char *oid, bool where);
/* Internal only: graph ownership/row lock is held by the dispatcher. */
extern char *bl_g0_validate_relation(Jsonb *p,bool registering,bool writing,char **pk,char **oid);
extern char *bl_g0_validate_current_relation(Jsonb *p,char **pk,char **oid);
extern void bl_g0_run_source(const char *sql,Jsonb *p,bool read_only);
/* Catalog-only latest snapshot under held table locks, never business rows. */
extern void bl_g0_run_current_catalog(const char *sql,Jsonb *p);
/* Expressions are trusted implementation fragments, never stored statement text. */
extern char *bl_g0_match_expression(const char *row,const char *filter,const char *predicates);
#endif
