CREATE FULLTEXT INDEX `claim_text` FOR (n:`Claim`) ON EACH [n.`text_index`] OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-no-stop-words',`fulltext.eventually_consistent`: false}};
CREATE CONSTRAINT `call_id` FOR (n:`Call`) REQUIRE (n.`id`) IS UNIQUE;
CREATE CONSTRAINT `claim_id` FOR (n:`Claim`) REQUIRE (n.`id`) IS UNIQUE;
CREATE CONSTRAINT `entity_id` FOR (n:`Entity`) REQUIRE (n.`id`) IS UNIQUE;
CREATE CONSTRAINT `source_id` FOR (n:`Source`) REQUIRE (n.`id`) IS UNIQUE;
CREATE CONSTRAINT `source_locator` FOR (n:`Source`) REQUIRE (n.`locator`) IS UNIQUE;
