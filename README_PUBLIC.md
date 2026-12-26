# Zippto Night Owl

## Project Overview

Zippto Night Owl is a data analytics project exploring the business sustainability of a late-night grocery delivery service and customer response to a free-delivery promotion.

The project demonstrates a reproducible analytics workflow covering data quality assessment, cleaning, business metric calculation, experiment evaluation, and dashboard development.

## Project Goals

- Build a structured data cleaning and reconciliation pipeline.
- Analyze business performance across time periods and locations.
- Evaluate customer ordering behavior and promotional performance.
- Develop an interactive analytics dashboard.
- Translate analytical findings into business decision support.

## Technologies

- Python 3.12
- Pandas and NumPy
- SQLite and SQL
- Streamlit
- Plotly
- Git

## Project Structure

- `src/` - Data cleaning, analysis, and experiment modules
- `sql/` - SQL validation and analysis queries
- `dashboard/` - Streamlit application, metric helpers, and tests
- `notebooks/` - Data exploration and cleaning notebook
- `data/` - Local challenge data and processed files, excluded from public source control

## Data Privacy

This project was developed using a competition dataset.

The original challenge files and customer-level processed datasets are not included in this public repository.

Permission to redistribute the challenge dataset and publish challenge-derived analytical results has not yet been verified. Detailed competition results and restricted data are maintained separately from the public code release.

## Local Setup

Python 3.12 is recommended.

Create a virtual environment:

```powershell
py -3.12 -m venv .venv
```

Install dependencies:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

The complete cleaning, analysis, and dashboard workflows require authorized competition data files, which are not distributed in this repository.

## Dashboard

The project includes a Streamlit dashboard for interactive analysis.

The current full dashboard requires protected local data files and is not yet configured for public hosting.

## Reproducibility

The project includes validation tests and independent SQL checks. Complete reproduction requires authorized access to the original challenge inputs and the documented local data preparation process.

## License

A license for the original code will be added after ownership and release terms are confirmed.

The competition dataset and its derived results are not covered by any proposed code license.