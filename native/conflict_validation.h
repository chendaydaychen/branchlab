#ifndef BRANCHLAB_CONFLICT_VALIDATION_H
#define BRANCHLAB_CONFLICT_VALIDATION_H
#include "postgres.h"
#include "utils/jsonb.h"
extern char *bl_validate_conflicts(Jsonb *p);
#endif
