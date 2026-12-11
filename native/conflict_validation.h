#ifndef BRANCHLAB_CONFLICT_VALIDATION_H
#define BRANCHLAB_CONFLICT_VALIDATION_H
#include "postgres.h"
#include "utils/jsonb.h"
extern char *bl_validate_conflicts(Jsonb *p);
extern char *bl_validate_conflicts_frame(Jsonb *p, char **observed_frame);
extern char *bl_validate_conflicts_mode(Jsonb *p, char **observed_frame, bool incremental);
/* Only for managed replay after a successful incremental observation. */
extern char *bl_observe_replay_unverifiable(Jsonb *p);
extern char *bl_collect_repair_frame(Jsonb *p);
extern char *bl_replay_unverifiable_from_frame(Jsonb *p, const char *frame);
#endif
