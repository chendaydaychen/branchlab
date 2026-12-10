#ifndef BRANCHLAB_PROPAGATION_WALK_H
#define BRANCHLAB_PROPAGATION_WALK_H
/* Private, SQL-free topo walk. Caller has certified all src indices < dst.
 * State integers: 0 VALID, 1 PENDING, 2 INVALID. Callback records direct-edge
 * provenance only, never ancestors. Used by the native round and C unit test.
 */
typedef struct BlWalkNode { int state,head,eager; } BlWalkNode;
typedef struct BlWalkPair { int dst,next; } BlWalkPair;
typedef struct BlWalkCounts { int conditional_pairs,eager_pairs; } BlWalkCounts;
typedef void (*BlPendingEdge)(void *,int,int);

static inline BlWalkCounts
bl_propagation_walk(int count,BlWalkNode *nodes,const BlWalkPair *pairs,BlPendingEdge record,void *context)
{
    BlWalkCounts counts={0,0};
    int i;
    for (i=0;i<count;i++) nodes[i].eager=nodes[i].state==2;
    for (i=0;i<count;i++)
    {
        int p;
        if (!nodes[i].state && !nodes[i].eager) continue;
        for (p=nodes[i].head;p>=0;p=pairs[p].next)
        {
            BlWalkNode *dst=&nodes[pairs[p].dst];
            if (nodes[i].eager) { dst->eager=1; counts.eager_pairs++; }
            if (!nodes[i].state) continue;
            counts.conditional_pairs++;
            if (dst->state<1) dst->state=1;
            if (record) record(context,p,nodes[i].state);
        }
    }
    return counts;
}
#endif
