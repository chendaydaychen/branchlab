#ifndef BRANCHLAB_GRAPH_GENERATIONS_H
#define BRANCHLAB_GRAPH_GENERATIONS_H
#include "postgres.h"
#include "utils/jsonb.h"

extern bool bl_generation_operation(const char *op);
extern void bl_generation_guard(const char *op, Jsonb *p);
extern char *bl_generation_call(const char *op, Jsonb *p);
#endif
