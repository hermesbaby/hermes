# Docker Image Publishing Setup

This repository is configured to automatically build and publish Docker images to Cloudsmith.io using GitHub Actions.

## Repository Setup

The Docker images are published to: `docker.cloudsmith.io/hermesbaby/hermes/hermes`

## Required GitHub Secrets

To enable automatic publishing, you need to set up the following secrets in your GitHub repository:

1. Go to your GitHub repository
2. Navigate to Settings → Secrets and variables → Actions
3. Add the following repository secrets:

### CLOUDSMITH_USER
Your Cloudsmith username (usually your Cloudsmith account username)

### CLOUDSMITH_API_KEY
Your Cloudsmith API key with push permissions to the repository.

To get your API key:
1. Log in to [Cloudsmith.io](https://cloudsmith.io)
2. Go to Account Settings → API Keys
3. Create a new API key with appropriate permissions
4. Copy the key and add it as `CLOUDSMITH_API_KEY` secret

## How it Works

The GitHub Actions workflow (`.github/workflows/release.yml`) will:

1. **Trigger on:**
   - Push to `main` or `develop` branches
   - Push of version tags (e.g., `v1.0.0`)
   - Pull requests to `main` or `develop`

2. **Build Process:**
   - Uses Docker Buildx for multi-platform builds (AMD64 and ARM64)
   - Builds the Docker image using the `Dockerfile`
   - Tags images based on branch/tag/PR context

3. **Image Tags:**
   - `latest` - for main branch
   - Branch name - for branch pushes
   - `v1.2.3`, `v1.2`, `v1` - for semantic version tags
   - `main-abc123` - SHA-based tags
   - `pr-123` - for pull requests

4. **Security:**
   - Runs Trivy vulnerability scanning
   - Uploads security results to GitHub Security tab

## Manual Docker Usage

The build pins Poetry 2.3.3 and installs main dependencies from the committed
`poetry.lock`. Keep the lockfile in sync with `pyproject.toml`.

You can build and run the image locally:

```bash
# Build the image
docker build -t hermes:local .

# Create a host directory writable by the image's UID/GID 1000.
mkdir -p hermes-data/content
# Set HERMES_API_TOKEN to a strong secret in your environment.
# Mount the parent containing both content and its private state.
docker run -p 127.0.0.1:8000:8000 \
  -e HERMES_BASE_DIRECTORY=/data/content \
  -e HERMES_API_TOKEN \
  -v "$PWD/hermes-data:/data" hermes:local

# Test liveness and readiness
curl http://localhost:8000/health
curl http://localhost:8000/ready
```

The container user must be able to write to the mounted parent, base directory,
and private sibling `/data/.content.hermes-state`. They must be on the same
filesystem. Account for user-namespace remapping when setting host ownership.
Mounting only `/data/content` does not persist the sibling state. Protect the
state from public access and maintain independent backups.

PUT and DELETE mutations are globally serialized across processes using
`flock`. Interrupted work is recovered at startup or the next mutation.
Replacement stages content and can have a missing-path window during
publication or rollback; no fsync-based durability or multi-request
consistency is guaranteed.

The literal PUT `/` may replace the base; DELETE `/` and nonliteral aliases
resolving to root are forbidden. `HERMES_URL_REGEX` authorizes canonical
mutation paths. Configure `HERMES_MAX_UPLOAD_BYTES`,
`HERMES_MAX_EXPANDED_BYTES`, and `HERMES_MAX_ARCHIVE_ENTRIES` to suit available
resources. The upload limit applies to the streamed raw request body, including
multipart overhead.

An unset or empty `HERMES_API_TOKEN` leaves mutations unauthenticated. For
production, use a rootless runtime, limit access through a TLS reverse proxy,
and use external authentication as appropriate; running as a non-root container
user alone is not a substitute.

## Pulling Published Images

Once published, you can pull images from Cloudsmith:

```bash
# Pull the latest image
docker pull docker.cloudsmith.io/hermesbaby/hermes/hermes:latest

# Pull a specific version
docker pull docker.cloudsmith.io/hermesbaby/hermes/hermes:v1.0.0

# For deployment, set IMAGE_DIGEST to a verified sha256:... digest:
docker pull "docker.cloudsmith.io/hermesbaby/hermes/hermes@$IMAGE_DIGEST"
```

Review base-image updates regularly, rebuild and scan the image, and deploy a
new verified digest. Pinning a digest alone does not provide security updates.

## Troubleshooting

### Build Failures
- Check that all dependencies in `pyproject.toml` are correct
- Ensure the Dockerfile builds successfully locally first

### Authentication Issues
- Verify `CLOUDSMITH_USER` and `CLOUDSMITH_API_KEY` secrets are set correctly
- Ensure the API key has push permissions to the repository
- Check that the repository namespace `hermesbaby/hermes` exists in Cloudsmith

### Access Issues
- Make sure your Cloudsmith repository is configured to allow the authentication method you're using
- Verify the repository is public or that you have appropriate access rights