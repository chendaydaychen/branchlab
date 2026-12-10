#ifndef BRANCHLAB_EXACT_OBSERVATION_H
#define BRANCHLAB_EXACT_OBSERVATION_H
/* Keep JSONB canonical representation and SQL NULL distinct from JSON null.
 * The C collation makes this comparison independent of locale. */
#define BL_EXACT_JSON(expr) "((" expr ")::text COLLATE \"C\")"
#endif
