#!/bin/bash
. ./liquibase-env.sh

docker run --rm --network bykstack -e LIQUIBASE_COMMAND_PASSWORD -v `pwd`/DSL/Liquibase/liquibase.properties:/liquibase/liquibase.properties -v `pwd`/DSL/Liquibase/changelog:/liquibase/changelog -v `pwd`/DSL/Liquibase/changelog.yaml:/liquibase/changelog.yaml -v `pwd`/DSL/Liquibase/data:/liquibase/data "$LIQUIBASE_IMAGE" --defaultsFile=/liquibase/liquibase.properties update
