# ERIMAR Cycles Adapter

Apache-2.0 API and queue wrapper for the Cycles standalone renderer in this repository. The repository root LICENSE applies.

## Scope and limits

This first adapter accepts Cycles XML scenes or ZIP packages containing exactly one XML scene and its relative assets. It does not render Blender .blend files. The existing XML exporter in src/app/io_export_cycles_xml.py identifies itself as a test exporter for an active mesh, not as a complete Blender scene exporter. Full Blender scenes require a Blender runtime or worker.

The Cycles source contains volumetric shader closures and OpenVDB/NanoVDB code. The container build enables OpenVDB/NanoVDB where its build dependencies permit. However, this adapter has not verified end-to-end import and rendering of VDB grids or full Blender volume scenes. Fog and smoke ingestion through this API therefore remain pending validation; the existence of volume code in Cycles does not prove that every Blender volume scene can be submitted as XML.

## API

- GET /healthz: liveness and renderer-binary availability.
- GET /v1/capabilities: authenticated engine and input capabilities.
- POST /v1/jobs: authenticated multipart job submission. The scene input is .xml or .zip. Optional fields are samples, width, height and threads. Returns a job ID.
- GET /v1/jobs/{job_id}: authenticated queue and render status.
- GET /v1/jobs/{job_id}/result: authenticated PNG output when the job completes.

All routes except /healthz require Authorization: Bearer ERIMAR_CYCLES_API_TOKEN. The token must contain at least 32 random characters. Render commands use an argument array, never a shell. Upload sizes, archive expansion, XML entities, asset paths, dimensions, sample counts, thread counts and queue depth are limited. Jobs and outputs persist in a named Docker volume.

## Run on an independent Linux VPS

1. Provision a separate Linux VPS with adequate RAM, CPU and storage for the Cycles build and rendering workload. This repo does not provision or pay for the VPS.
2. Clone this repository on that server and enter adapters/erimar-cycles-api.
3. Copy .env.example to .env and generate ERIMAR_CYCLES_API_TOKEN on the VPS with: openssl rand -hex 32.
4. Start the container with: docker compose up -d --build.
5. Keep port 8781 bound to loopback. Put an authenticated HTTPS reverse proxy or an outbound private tunnel in front before connecting a remote REA node.
6. Check GET /healthz, then authenticate and inspect GET /v1/capabilities.

The first image build downloads platform libraries and compiles the pinned Cycles source. Build time and memory depend on the VPS. The supplied image is CPU-only. CUDA/OptiX/HIP requires a GPU-capable VPS, matching host drivers/toolkits, GPU container runtime configuration and a separately validated build. Do not select a GPU device in the CPU-only image.

## Container hardening and operations

The sample Compose service runs as an unprivileged user, uses a read-only container root, drops Linux capabilities, enables no-new-privileges, and applies process, memory and CPU limits. The API listens on container port 8781, but host port binding is loopback-only by default.

Only one render worker runs per service instance. Back up the persistent volume and define an output-retention policy before production use; automatic old-job cleanup is not included in this first version.

## License

The adapter is covered by the repository's Apache-2.0 license. Preserve the required license and notice information when redistributing.
