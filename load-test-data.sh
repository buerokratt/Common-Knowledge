#!/bin/bash

. ./liquibase-env.sh

docker run --rm --network bykstack -e LIQUIBASE_COMMAND_PASSWORD -v `pwd`/DSL/Liquibase/liquibase.properties:/liquibase/liquibase.properties -v `pwd`/DSL/Liquibase/test_data_changelog:/liquibase/test_data_changelog -v `pwd`/DSL/Liquibase/test.yaml:/liquibase/changelog.yaml -v `pwd`/DSL/Liquibase/data:/liquibase/data "$LIQUIBASE_IMAGE" --defaultsFile=/liquibase/liquibase.properties --contexts=test update
