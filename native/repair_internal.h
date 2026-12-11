#ifndef BRANCHLAB_REPAIR_INTERNAL_H
#define BRANCHLAB_REPAIR_INTERNAL_H

#include "postgres.h"
#include "utils/jsonb.h"

extern bool bl_repair_available(Jsonb *p);
extern bool bl_repair_operation(const char *op);
extern void bl_repair_guard(const char *op, Jsonb *p);
extern char *bl_repair_call(const char *op, Jsonb *p);
extern void bl_repair_check_source(Jsonb *p);
extern void bl_repair_check_templates(Jsonb *p);
extern char *bl_repair_observe(Jsonb *p);
extern char *bl_repair_observe_frame(Jsonb *p, char **frame);
extern char *bl_repair_observe_mode(Jsonb *p, char **frame, bool incremental);
extern char *bl_repair_start(Jsonb *p, bool eager, const char *report);
extern char *bl_repair_start_mode(Jsonb *p, bool eager, const char *report,
                                 bool frame_replay, const char *full_observation);
extern char *bl_repair_execute(const char *op, Jsonb *p);
extern char *bl_repair_execute_frame(const char *op, Jsonb *p, Jsonb *attempt);
extern char *bl_repair_resolve_template(Jsonb *p, bool writing);
extern char *bl_reuse_plan(Jsonb *p, bool install);
extern Jsonb *bl_reuse_evidence(Jsonb *p);
extern const char *bl_reuse_predicate(Jsonb *spec, Jsonb *values);

extern void bl_repair_query(const char *sql, Jsonb *p);
extern char *bl_repair_cell(uint64 row, int col);
extern char *bl_repair_one(const char *sql, Jsonb *p);
extern void bl_repair_require(const char *sql, Jsonb *p, const char *message);
extern Jsonb *bl_repair_parse(const char *s);
extern Jsonb *bl_repair_merge(Jsonb *p, const char *object);
extern JsonbValue *bl_repair_field(Jsonb *p, const char *key);
extern char *bl_repair_json(JsonbValue *value);

#endif
