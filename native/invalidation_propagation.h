#ifndef BRANCHLAB_INVALIDATION_PROPAGATION_H
#define BRANCHLAB_INVALIDATION_PROPAGATION_H
#include "postgres.h"
#include "utils/jsonb.h"
extern char *bl_propagate_invalidations(Jsonb *p);
extern char *bl_propagate_invalidations_frame(Jsonb *p, char **observed_frame);
extern char *bl_propagate_invalidations_mode(Jsonb *p, char **observed_frame, bool incremental);
#endif
