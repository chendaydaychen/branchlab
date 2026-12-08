#ifndef BRANCHLAB_EFFECTIVE_SETS_H
#define BRANCHLAB_EFFECTIVE_SETS_H
#include "postgres.h"
#include "utils/jsonb.h"
extern bool bl_sets_operation(const char *op);
/* Called inside the existing SPI connection, AFTER graph ownership/lock check. */
extern char *bl_sets_call(const char *op, Jsonb *payload);
#endif
