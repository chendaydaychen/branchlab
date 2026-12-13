EXTENSION = branchlab_g0
MODULE_big = branchlab_g0
OBJS = branchlab_g0.o effective_sets.o pruning_rules.o core_graph.o semantic_nodes.o semantic_graph.o conflict_validation.o invalidation_propagation.o private_write_set.o
DATA = branchlab_g0--1.0.sql branchlab_g0--1.0--1.1.sql branchlab_g0--1.1--1.2.sql branchlab_g0--1.2--1.3.sql branchlab_g0--1.3--1.4.sql branchlab_g0--1.4--1.5.sql branchlab_g0--1.5--1.6.sql branchlab_g0--1.6--1.7.sql
DATA_built = branchlab_g0--1.1.sql branchlab_g0--1.2.sql branchlab_g0--1.3.sql branchlab_g0--1.4.sql branchlab_g0--1.5.sql branchlab_g0--1.6.sql branchlab_g0--1.7.sql
OBJS += repair_workspace.o reuse_contracts.o graph_generations.o final_commit.o
OBJS += semantic_commit.o graph_runtime.o
OBJS += frozen_graph_runtime.o
OBJS += repair_read_frame.o graph_materialization.o
ifeq ($(BRANCHLAB_FROZEN_RUNTIME),reference)
PG_CPPFLAGS += -DBRANCHLAB_FROZEN_REFERENCE
endif
ifeq ($(BRANCHLAB_FROZEN_RUNTIME),compare)
PG_CPPFLAGS += -DBRANCHLAB_FROZEN_COMPARE
endif
ifeq ($(BRANCHLAB_CERTIFICATION),compare)
PG_CPPFLAGS += -DBRANCHLAB_COMPARE_CERTIFICATION -DBRANCHLAB_COMPARE_OBSERVATION
PG_CPPFLAGS += -DBRANCHLAB_COMPARE_REPAIR_FRAME
endif
ifeq ($(BRANCHLAB_CERTIFICATION),reference)
PG_CPPFLAGS += -DBRANCHLAB_REFERENCE_CERTIFICATION
endif
DATA += branchlab_g0--1.7--1.8.sql branchlab_g0--1.8--1.9.sql branchlab_g0--1.9--1.10.sql
DATA_built += branchlab_g0--1.8.sql branchlab_g0--1.9.sql branchlab_g0--1.10.sql
DATA += branchlab_g0--1.10--1.11.sql branchlab_g0--1.11--1.12.sql
DATA_built += branchlab_g0--1.11.sql branchlab_g0--1.12.sql
DATA += branchlab_g0--1.12--1.13.sql
DATA_built += branchlab_g0--1.13.sql
DATA += branchlab_g0--1.13--1.14.sql
DATA_built += branchlab_g0--1.14.sql
DATA += branchlab_g0--1.14--1.15.sql
DATA_built += branchlab_g0--1.15.sql
DATA += branchlab_g0--1.15--1.16.sql
DATA_built += branchlab_g0--1.16.sql
DATA += branchlab_g0--1.16--1.17.sql
DATA_built += branchlab_g0--1.17.sql
DATA += branchlab_g0--1.17--1.18.sql
DATA_built += branchlab_g0--1.18.sql
DATA += branchlab_g0--1.18--1.19.sql
DATA_built += branchlab_g0--1.19.sql
DATA += branchlab_g0--1.19--1.20.sql
DATA_built += branchlab_g0--1.20.sql
DATA += branchlab_g0--1.20--1.21.sql
DATA_built += branchlab_g0--1.21.sql
PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)

invalidation_propagation.o: invalidation_propagation.h propagation_walk.h conflict_validation.h semantic_graph.h
private_write_set.o: private_write_set.h execution_helpers.h
branchlab_g0.o core_graph.o conflict_validation.o: private_write_set.h execution_helpers.h

branchlab_g0--1.1.sql: branchlab_g0--1.0.sql branchlab_g0--1.0--1.1.sql
	cat $^ > $@

branchlab_g0--1.2.sql: branchlab_g0--1.1.sql branchlab_g0--1.1--1.2.sql
	cat $^ > $@

branchlab_g0--1.3.sql: branchlab_g0--1.2.sql branchlab_g0--1.2--1.3.sql
	cat $^ > $@

branchlab_g0--1.4.sql: branchlab_g0--1.3.sql branchlab_g0--1.3--1.4.sql
	cat $^ > $@

branchlab_g0--1.5.sql: branchlab_g0--1.4.sql branchlab_g0--1.4--1.5.sql
	cat $^ > $@

branchlab_g0--1.6.sql: branchlab_g0--1.5.sql branchlab_g0--1.5--1.6.sql
	cat $^ > $@

branchlab_g0--1.7.sql: branchlab_g0--1.6.sql branchlab_g0--1.6--1.7.sql
	cat $^ > $@

branchlab_g0--1.8.sql: branchlab_g0--1.7.sql branchlab_g0--1.7--1.8.sql
	cat $^ > $@

branchlab_g0--1.9.sql: branchlab_g0--1.8.sql branchlab_g0--1.8--1.9.sql
	cat $^ > $@

branchlab_g0--1.10.sql: branchlab_g0--1.9.sql branchlab_g0--1.9--1.10.sql
	cat $^ > $@

branchlab_g0--1.11.sql: branchlab_g0--1.10.sql branchlab_g0--1.10--1.11.sql
	cat $^ > $@

branchlab_g0--1.12.sql: branchlab_g0--1.11.sql branchlab_g0--1.11--1.12.sql
	cat $^ > $@

branchlab_g0--1.13.sql: branchlab_g0--1.12.sql branchlab_g0--1.12--1.13.sql
	cat $^ > $@

branchlab_g0--1.14.sql: branchlab_g0--1.13.sql branchlab_g0--1.13--1.14.sql
	cat $^ > $@

branchlab_g0--1.15.sql: branchlab_g0--1.14.sql branchlab_g0--1.14--1.15.sql
	cat $^ > $@

branchlab_g0--1.16.sql: branchlab_g0--1.15.sql branchlab_g0--1.15--1.16.sql
	cat $^ > $@

branchlab_g0--1.17.sql: branchlab_g0--1.16.sql branchlab_g0--1.16--1.17.sql
	cat $^ > $@

repair_read_frame.o branchlab_g0.o repair_workspace.o graph_generations.o: repair_read_frame.h

branchlab_g0.o repair_workspace.o reuse_contracts.o semantic_nodes.o: repair_internal.h
branchlab_g0.o graph_generations.o: graph_generations.h
graph_generations.o: repair_internal.h
graph_generations.o final_commit.o: final_commit.h
repair_workspace.o final_commit.o semantic_commit.o: exact_observation.h
repair_workspace.o: conflict_validation.h
final_commit.o semantic_commit.o: semantic_commit.h
final_commit.o graph_runtime.o graph_generations.o: graph_runtime.h
frozen_graph_runtime.o branchlab_g0.o graph_generations.o final_commit.o semantic_commit.o conflict_validation.o: frozen_graph_runtime.h

branchlab_g0--1.18.sql: branchlab_g0--1.17.sql branchlab_g0--1.17--1.18.sql
	cat $^ > $@

branchlab_g0.o graph_materialization.o: graph_materialization.h

branchlab_g0--1.19.sql: branchlab_g0--1.18.sql branchlab_g0--1.18--1.19.sql
	cat $^ > $@

branchlab_g0--1.20.sql: branchlab_g0--1.19.sql branchlab_g0--1.19--1.20.sql
	cat $^ > $@

branchlab_g0--1.21.sql: branchlab_g0--1.20.sql branchlab_g0--1.20--1.21.sql
	cat $^ > $@
