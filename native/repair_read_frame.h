#ifndef BRANCHLAB_REPAIR_READ_FRAME_H
#define BRANCHLAB_REPAIR_READ_FRAME_H
#include "postgres.h"
#include "utils/jsonb.h"

extern void bl_repair_frame_check_transaction(Jsonb *p);
extern char *bl_repair_frame_store(Jsonb *p, const char *frame, bool acquired);
extern Jsonb *bl_repair_frame_load(Jsonb *attempt, const char *oid);
extern char *bl_repair_frame_exact(Jsonb *attempt, Jsonb *request, Jsonb *slice, const char *oid);
extern void bl_repair_frame_finish(Jsonb *attempt);
#endif
