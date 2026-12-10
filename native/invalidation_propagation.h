#ifndef BRANCHLAB_INVALIDATION_PROPAGATION_H
#define BRANCHLAB_INVALIDATION_PROPAGATION_H
#include "postgres.h"
#include "utils/jsonb.h"
extern char *bl_propagate_invalidations(Jsonb *p);
#endif
