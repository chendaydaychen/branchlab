#ifndef BRANCHLAB_PRUNING_RULES_H
#define BRANCHLAB_PRUNING_RULES_H
#include "postgres.h"
#include "utils/jsonb.h"
/* Existing dispatcher checks ownership, and holds the graph row lock first. */
extern bool bl_pruning_operation(const char *op);
extern char *bl_pruning_call(const char *op,Jsonb *payload);
#endif
