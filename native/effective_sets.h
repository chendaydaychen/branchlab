#ifndef BRANCHLAB_EFFECTIVE_SETS_H
#define BRANCHLAB_EFFECTIVE_SETS_H
#include "postgres.h"
#include "utils/jsonb.h"
extern bool bl_sets_operation(const char *op);
/* Called inside the existing SPI connection, AFTER graph ownership/lock check. */
extern char *bl_sets_call(const char *op, Jsonb *payload);
typedef struct BlBitmap
{
    int size;
    unsigned char *bits;
} BlBitmap;
extern BlBitmap bl_bitmap_decode(int size,const char *hex);
extern bool bl_bitmap_contains(BlBitmap bitmap,int position);
/* Union only within u; materialize once per universe, count edge references. */
extern char *bl_sets_union_materialize(Jsonb *p,int64 universe_id,int64 *references);
#endif
