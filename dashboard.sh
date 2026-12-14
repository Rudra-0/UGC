#!/bin/sh
# Start the dashboard at http://localhost:8501
cd "$(dirname "$0")" && exec .venv/bin/streamlit run app.py --server.headless true --server.address localhost --browser.gatherUsageStats false "$@"
