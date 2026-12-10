#ifndef BRANCHLAB_SEMANTIC_COMMIT_H
#define BRANCHLAB_SEMANTIC_COMMIT_H
#include "postgres.h"
#include "utils/jsonb.h"

extern Jsonb *bl_certify_semantic(Jsonb *source, Jsonb *raw_certificate);
#endif
