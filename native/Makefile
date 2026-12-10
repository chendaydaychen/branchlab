EXTENSION = branchlab_g0
MODULE_big = branchlab_g0
OBJS = branchlab_g0.o effective_sets.o pruning_rules.o core_graph.o semantic_nodes.o semantic_graph.o conflict_validation.o
DATA = branchlab_g0--1.0.sql branchlab_g0--1.0--1.1.sql branchlab_g0--1.1--1.2.sql branchlab_g0--1.2--1.3.sql branchlab_g0--1.3--1.4.sql branchlab_g0--1.4--1.5.sql
DATA_built = branchlab_g0--1.1.sql branchlab_g0--1.2.sql branchlab_g0--1.3.sql branchlab_g0--1.4.sql branchlab_g0--1.5.sql
PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)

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
