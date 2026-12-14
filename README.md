# FTC Scouting

The repository contains the Tamán Keet FRC/FTC scouting PWA and a local video-analysis package.

## PWA

Install dependencies with `npm ci` and run the development server with `npm run dev`. Changes pushed to `master` are published to GitHub Pages by the repository workflow.

## Local video analysis

The [`local-scouting`](local-scouting/README.md) package contains the FastAPI backend, FFmpeg/Qwen local analysis, and the n8n workflow export. It is designed to run on a scouting PC and is not deployed to GitHub Pages. Setup and privacy notes are in that folder's README.

The repository intentionally excludes recordings, generated scouting data, model weights, credentials, and local environment files.
