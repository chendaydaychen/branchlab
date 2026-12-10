#ifndef BRANCHLAB_FINAL_COMMIT_H
#define BRANCHLAB_FINAL_COMMIT_H
#include "postgres.h"
#include "utils/jsonb.h"

extern bool bl_commit_available(Jsonb *p);
extern bool bl_commit_has_receipt(Jsonb *p);
extern char *bl_commit_receipt(Jsonb *p);
extern char *bl_final_commit(Jsonb *p, Jsonb *source);
extern char *bl_certify_frame(Jsonb *p, const char *frame);
extern void bl_generation_check_committable(Jsonb *p, Jsonb *source);
#endif
