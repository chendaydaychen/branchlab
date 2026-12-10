#ifndef BRANCHLAB_GRAPH_RUNTIME_H
#define BRANCHLAB_GRAPH_RUNTIME_H
#include "postgres.h"
#include "utils/jsonb.h"

typedef struct GraphRuntime GraphRuntime;
extern GraphRuntime *bl_graph_runtime_load(Jsonb *identity);
extern Jsonb *bl_graph_runtime_certify(GraphRuntime *runtime, Jsonb *identity, Jsonb *frame, char **metrics);
#endif
