#ifndef BRANCHLAB_FINAL_COMMIT_H
#define BRANCHLAB_FINAL_COMMIT_H
#include "postgres.h"
#include "utils/jsonb.h"
#include "graph_runtime.h"

extern bool bl_commit_available(Jsonb *p);
extern bool bl_commit_has_receipt(Jsonb *p);
extern char *bl_commit_receipt(Jsonb *p);
extern char *bl_final_commit(Jsonb *p, Jsonb *source, bool physical);
extern GraphRuntime *bl_prepare_raw_certification(Jsonb *p);
extern Jsonb *bl_certify_frame(GraphRuntime *runtime, Jsonb *p, Jsonb *frame, char **metrics);
extern void bl_generation_check_committable(Jsonb *p, Jsonb *source);
#endif
