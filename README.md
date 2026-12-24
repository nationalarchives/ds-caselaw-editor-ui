# The National Archives: Find Case Law

This repository is part of the [Find Case Law](https://caselaw.nationalarchives.gov.uk/) project at [The National Archives](https://www.nationalarchives.gov.uk/). For more information on the project, check [the documentation](https://github.com/nationalarchives/ds-find-caselaw-docs).

# Editor Interface

![Tests](https://img.shields.io/github/actions/workflow/status/nationalarchives/ds-caselaw-editor-ui/ci.yml?branch=main&label=tests)
![Code Coverage](https://img.shields.io/codecov/c/github/nationalarchives/ds-caselaw-editor-ui)

An interface for editors to modify content metadata for the Find Case Law service. There are some [differences in the UI](docs/user-groups.md) depending
on your user group.

## Local development

This project uses Docker to create a consistent environment for local development.

On macOS and Windows, Docker requires [Docker
Desktop](https://www.docker.com/products/docker-desktop) to be installed. Linux
users should install the Docker engine using their distribution's package
manager or [download a `.deb` or
`.rpm`](https://docs.docker.com/engine/install/)

Once installed, we need to build our containers. We use
[`docker compose`](https://docs.docker.com/compose/) to orchestrate the
building of the project's containers:

### Services

- **`django`** — The application container, built from a local dev Dockerfile by default
- **`postgres`** — PostgreSQL database
- **`marklogic`** — Local MarkLogic instance (included in compose by default). `marklogic-setup` puts test documents in it
- **`e2e_tests`** — Playwright end-to-end tests (opt-in via `--profile e2e_tests`)

### Compose files

#### `docker-compose.yml` — Local development (default)

The base compose file uses the local dev Dockerfile (`compose/local/django/Dockerfile`). This stage installs all dependencies (including dev dependencies) but does **not** run the application server — instead it runs `tail -f /dev/null` so the container stays alive and you use `fab run` or `docker exec` to start the Django dev server, watch Sass, etc. Source code is mounted from the host (`.:/app:z`) so edits are reflected immediately without rebuilding.

#### `docker-compose.prod-test.yml` — Production image verification

This override file targets the production `Dockerfile`, which is the same image deployed to AWS ECS. Key differences from the local stage:

- **No volume mounts** — the app runs entirely from the files baked into the image, exactly as it would in production.
- **Separate entrypoint and start scripts** — `docker/entrypoint` waits for Postgres and runs migrations, then `docker/start` compiles frontend assets (`npm run build`), collects static files (`collectstatic`), and starts gunicorn on port 5000.
- **Runs as the `django` user** — not root, matching the production security model.
- **Includes a healthcheck** — polls `http://localhost:5000/check` to confirm the app is actually serving traffic, not just that the container started.

You won't use this during normal development, but it lets you catch production-only failures locally — for example, file permission issues, missing static assets, or entrypoint bugs that volume mounts would mask. CI runs this automatically on every push using `docker compose ... up --build --wait` to verify the production image builds and starts successfully before merging.

To verify the production image locally:

```console
docker compose -f docker-compose.yml -f docker-compose.prod-test.yml up --build --wait django
```

## Getting started

**NOTE**: For any of the following commands to work, you must first [install Fabric](https://www.fabfile.org/installing.html). Once installed, you can type `fab -l` to see a list of available commands.

**NOTE**: The `.env.example` file contains references to AWS tokens, such as `AWS_ACCESS_KEY_ID`, `AWS_SECRET_KEY` and `AWS_ENDPOINT_URL`. These should only be populated if you are testing locally with `localstack` (though the values do not matter, you can use anything). Leaving them blank will default to your configured AWS account.

### 1. Create a `.env` file

```console
$ cp .env.example .env
```

### 2. MarkLogic

This app gets its documents from a MarkLogic database, which is configured in [ds-caselaw-marklogic](https://github.com/nationalarchives/ds-caselaw-marklogic).

By default (`VCR_ENABLED=true` in your `.env`) it replays recorded MarkLogic responses instead, which only cover the pages used by the end-to-end tests. To see anything else, use either a local or the staging database.

For a local database with a few test documents in it, set these in your `.env`:

```console
VCR_ENABLED=false
MARKLOGIC_HOST=marklogic
MARKLOGIC_USER=caselaw-editor-ui
MARKLOGIC_PASSWORD=caselaw-editor-ui
```

`fab run` then sets it up for you, which takes a minute or two the first time. You don't need a copy of ds-caselaw-marklogic. You can also run this step on its own with `fab setup-marklogic`. To start again from an empty database, run `docker compose down marklogic --volumes` first.

Alternatively, TNA/dxw developers can connect to the shared [staging MarkLogic database](https://national-archives.atlassian.net/wiki/spaces/DFCL/pages/1152974873/MarkLogic+database+location) via VPN by setting `VCR_ENABLED=false`, `MARKLOGIC_HOST`, `MARKLOGIC_USER`, and `MARKLOGIC_PASSWORD` in your `.env` file.

### 3. Create Docker network

The compose files in this repo and in other caselaw services share an external network named `caselaw`. Create it if it does not yet exist:

```console
docker network create caselaw
```

### 4. Build Docker containers

```console
$ fab build
```

### 5. Start Docker containers

If you have previously run the ds-caselaw-public-ui app or the MarkLogic container from ds-caselaw-marklogic, you may
need to stop them before you can run these.

```console
$ fab start
```

### 6. Add a django user so you can log in

```console
$ fab sh
root# ./manage.py createsuperuser
root# exit
$
```

Superusers get no special permissions in the editor UI. To be able to publish, edit and so on, create a group called `Editors` in the Django admin and add your user to it. The app logs a system check warning (`judgments.W001`) until this group exists.

### 7. Run a 'development' web server

```console
$ fab run
```

### 8. Access the site

<http://127.0.0.1:3000>

**NOTE**: Compiled CSS is not included and therefore needs to be built initially, and after each git pull.

## Quick start with `fab run`

While it's handy to be able to access the django container via a shell and interact with it directly, sometimes all you
want is to view the site in a web browser. In these cases, you can use:

```console
$ fab run
```

This command takes care of the following:

1. Starting all of the necessary Docker containers
2. Installing any new python dependencies
3. Applying any new database migrations
4. Starting the Django development server
5. Watching the Sass and JavaScript files for changes

You can then access the site in your browser as usual:

<http://127.0.0.1:3000>

(NOTE: The output of the asset and JS builds are logged in the ./assets.log file)

#### Fixing an issue when another project is already running

When starting up, if you encounter an error message like this:

`ERROR: for postgres Cannot start service postgres: driver failed programming external connectivity on endpoint ds-caselaw-editor-ui_postgres_1 (0fb7572d583761d3a348e8fd9139b0007638a17c6f91b15e8678f2575f94ffa7): Bind for 0.0.0.0:5432 failed: port is already allocated`

It's because the public UI project is still running, you'll need to reopen that project and run the command `fab stop`.
Now go back to the Editor UI project and use the same command `fab stop`.
Now you can restart the project up again with `fab run`.

If the error is for `marklogic`, the MarkLogic container from ds-caselaw-marklogic is still running. Stop it by running
`docker compose stop` in that project.

### Localstack

The button that submits an edited document needs S3 and SNS services
to function (as it copies files across and notifies the enrichment
service that it might have been published).

Before you do this you will need to `pip install awscli-local` and you will probably want **version 1** of the AWS CLI
tools. Version 2 may cause things to explode in unexpected ways, as it's not fully supported by LocalStack.

Start it up by running from the `ds-caselaw-ingester` repo:

```console
docker compose up -d
```

and then, in this repo (on your machine, not the Docker image):

```console
script/setup-localstack.sh
```

That script will create in localstack a `caselaw-stg-judgment-updated` SNS
topic and `public-` and `private-asset-buckets` for S3.

### Running tests

```console
$ fab test
```

You can also pass arguments to pytest

```console
$ fab test --test="-k specific_test_to_run"
```

## Setting up the pre-commit hooks (strongly advised)

To use this, you will need to install [pre-commit](https://pre-commit.com/) on your development machine, typically using `pip install pre-commit`.

Install the git hooks configured in `.pre-commit-config.yaml` with:

`pre-commit install`

This will set up various checks including Python linting and style checks when you commit and push to the repo and alert you to any linting issues that will cause CI to fail.

## Setting up commit signing.

Any commit that's merged to `main` needs to be [signed](https://docs.github.com/en/authentication/managing-commit-signature-verification/signing-commits), to ensure the identity of the author is who they say they are.

We recommend signing with your ssh key, as it's probably the easiest method of doing so. Assuming you already have an ssh key created, just follow the following steps:

- Add your SSH key as a _signing key_ in your [github account](https://github.com/settings/keys) - note this is different to an _authentication key_, which you likely already have set up. You can use the same key for both purposes, but you need to add it separately for each one twice.
- In your terminal, run the following commands. This assumes you want to set up commit signing by default for all repositories. If you don't want this for whatever, reason, leave out the `--global` flag (but in that case you'll have to remember to repeat these steps in every TNA repository you work on):
  - Enable signing with `git config --global commit.gpgsign true`
  - Specify that we'll use SSH for signing with: `git config --global gpg.format ssh`
  - Specify the key you'll use to sign. If it's not id_rsa.pub, give the correct path here: `git config --global user.signingkey ~/.ssh/id_rsa.pub`

If you have already made some unsigned commits on a branch before setting up signing, you'll need to sign them before they can be merged. You can do this by rebasing, typically using for example `git rebase --force-rebase main` then doing a force push. Care should obviously be taken here however, especially if there's anyone else working on your branch!

## Front end development

Included in this repository is:

- Webpack and Babel for transpiling JavaScript
- Sass for compiling CSS

### Working with SASS/CSS

- Ensure you have NodeJS & NPM installed.
- To watch and build the site SASS, run `npm run start-sass`
- To modify styles, navigate to the `sass` folder in your editor.

### Working with local copies of shared `nationalarchives/ds-caselaw-frontend`

To use a local development copy of `nationalarchives/ds-caselaw-frontend`, for example to use your local copy of the shared CSS instead of what's currently in it's github repo's main branch:

```console
npm link ../path/to/your/copy/nationalarchives/ds-caselaw-frontend
```

To stop using your local copy, you can then run:

```console
npm unlink ../path/to/your/copy/nationalarchives/ds-caselaw-frontend
```

### Working with JavaScript

- In a new terminal session run `npm run start-scripts` to kick off a Webpack watch task

### Debugging Templates

By default, When encountering an undefined variable in a template, Django will return an empty string, which is useful in production to avoid unnecessary 500 errors, but not so useful in development, as it makes things difficult to debug.
In order to debug template problems, you can add `TEMPLATE_DEBUG=1` to your .env file, and undefined variables will show up as eg `{{ variable_name }}`.

## Authentication

To login or signup to the staging application, go to `http://localhost:3000/accounts/login`. From there you will be able to log in to an existing account.

To set up the first administrator account or recreate an account if the login credentials no longer work, run the following procedure:

1. Make sure that both the Docker container and the VPN are running.
2. Check that the Fab Build is also running by opening a terminal window and typing `fab start`, this should return a message to say it's up to date.
3. Now open a new terminal window and create a new superuser account by running the following commands:

- Type `docker compose exec django bash` and hit return
- Now type `python manage.py createsuperuser`and hit return, This will show the set username of `root`. You can change this to something else to make it more personal – but it can be left as it is. If you want to change it, type in your new username and hit return if you are happy with leaving it as `root` also just hit return.
- It will now ask you for your email address, type this in and hit return.
- Lastly, you will require a password, There are no rules to follow so it can be what you want. You will need to re-type your password so that it is validated.
- Success – your superuser account is now created.
  Head back over to `http://localhost:3000/accounts/login` and input your new login credentials to gain access to the Editor UI local instance.

Superuser alone cannot use editor-only actions (including metadata judge editing in the aside). Add the account to the **Editors** group, for example:

```console
docker compose exec django python manage.py shell -c "
from django.contrib.auth.models import Group, User
editors, _ = Group.objects.get_or_create(name='Editors')
User.objects.get(username='root').groups.add(editors)
"
```

CI E2E runs the same step after `createsuperuser`.

## Deleting judgments on production

Currently there is no way for the editors to delete a judgment from the production site, if the judgment has been assigned
a neutral citation number. Until this functionality is built into the editor UI, judgments need to be deleted manually.
Editors will create a Trello ticket with the URI of the judgment they need removed from the site.

To do this:

- Log in to the [production XQuery console](http://caselaw-alb-16tn9udgqba77-1339658714.eu-west-2.elb.amazonaws.com:8000/qconsole/)
- Get the [XQuery to delete a judgment from the API Client](https://github.com/nationalarchives/ds-caselaw-custom-api-client/blob/main/src/caselawclient/xquery/delete_judgment.xqy)
  (Often there is a pre-existing tab in the XQuery console with this in)
- Add the URI of the judgment to delete to the script; e.g. `declare variable $uri := '<your URI here>'`. Don't forget
  URIs in Marklogic begin with a slash and end in `.xml`
- Run the script, if it is successful it will return no output

## Deployment

<!-- last_review: 2026-04-08 -->

See the [deployment documentation](docs/DEPLOY.md).
