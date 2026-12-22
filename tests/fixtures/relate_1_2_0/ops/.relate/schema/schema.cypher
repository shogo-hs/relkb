CREATE FULLTEXT INDEX `procedure_text` FOR (n:`Procedure`) ON EACH [n.`search_index`] OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-no-stop-words',`fulltext.eventually_consistent`: false}};
CREATE CONSTRAINT `op_id` FOR (n:`Op`) REQUIRE (n.`id`) IS UNIQUE;
CREATE CONSTRAINT `op_trace` FOR (n:`Op`) REQUIRE (n.`trace`) IS UNIQUE;
CREATE CONSTRAINT `procedure_id` FOR (n:`Procedure`) REQUIRE (n.`id`) IS UNIQUE;
CREATE CONSTRAINT `run_id` FOR (n:`Run`) REQUIRE (n.`id`) IS UNIQUE;
CREATE CONSTRAINT `step_id` FOR (n:`Step`) REQUIRE (n.`id`) IS UNIQUE;
CREATE CONSTRAINT `vocab_name` FOR (n:`Vocab`) REQUIRE (n.`name`) IS UNIQUE;
