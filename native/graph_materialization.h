#ifndef BRANCHLAB_GRAPH_MATERIALIZATION_H
#define BRANCHLAB_GRAPH_MATERIALIZATION_H
#include "postgres.h"
#include "utils/jsonb.h"
#include "utils/timestamp.h"

typedef struct CapturedRow
{
    char *value, *version, *key;
    bool matches;
    char *producer, *intent;
} CapturedRow;

typedef struct BlMaterializationStats
{
    const char *mode;
    uint64 rows, cells, bytes, batches, transferred, fresh, hits;
    uint64 inserts[4], calls[5];
    double ms[5], total_ms;
    uint64 peak_bytes;
    char *witness;
} BlMaterializationStats;

enum { BL_MAT_NODE, BL_MAT_RESOLVE, BL_MAT_READ, BL_MAT_RAW, BL_MAT_TRANSFER };
extern void bl_materialization_query(const char *, Jsonb *, BlMaterializationStats *, int);
extern char *bl_materialization_stats(BlMaterializationStats *);
extern char *bl_capture_read_batch(Jsonb *, const char *, const char *, CapturedRow *, uint64,
                                 Jsonb *, BlMaterializationStats *);
#endif
