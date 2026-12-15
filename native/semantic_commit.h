#ifndef BRANCHLAB_SEMANTIC_COMMIT_H
#define BRANCHLAB_SEMANTIC_COMMIT_H
#include "postgres.h"
#include "utils/jsonb.h"

typedef struct FinalAuthorityWitness FinalAuthorityWitness;
extern bool bl_validate_exact_reuse_lineage(Jsonb *source);
extern Jsonb *bl_repair_set_guard(Jsonb *p);
extern char *bl_check_frozen_authority(Jsonb *source);
extern FinalAuthorityWitness *bl_prepare_final_authority(Jsonb *identity, Jsonb *source);
extern char *bl_final_authority_timings(const FinalAuthorityWitness *witness);
extern int bl_final_authority_audits(const FinalAuthorityWitness *witness);
extern char *bl_final_frozen_metrics(const FinalAuthorityWitness *witness);
extern Jsonb *bl_certify_semantic(Jsonb *identity, Jsonb *raw_certificate, FinalAuthorityWitness *witness);
#endif
