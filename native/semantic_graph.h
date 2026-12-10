#ifndef BRANCHLAB_SEMANTIC_GRAPH_H
#define BRANCHLAB_SEMANTIC_GRAPH_H
#include "postgres.h"
#include "utils/jsonb.h"
extern bool bl_semantic_graph_operation(const char *op);
/* Dispatcher has already verified session identity and locked the graph. */
extern char *bl_semantic_graph_call(const char *op,Jsonb *p);
#endif
