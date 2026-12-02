# L'ambiente Python dei tre servizi sul server: regolatore, emporia e
# riscaldamento. Contiene solo Python e le librerie. Il codice e i file di
# stato NON stanno qui: sono la cartella del progetto, montata com'e' (vedi
# docker-compose.yml qui accanto). Dopo un deploy basta riavviare i container,
# senza ricostruire l'immagine; la si ricostruisce solo se cambia un
# requirements*.txt o questo file.
#
# Python 3.13, come sul Raspberry (3.13.5).
FROM python:3.13-slim

# tzdata: con TZ=Europe/Rome l'ora italiana decide il cambio di giorno dei
# contatori, la previsione delle 20 e il riepilogo delle 23
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

# Tre ambienti separati, come i tre venv del Pi: le librerie di Emporia
# (boto3, urllib3 ...) non possono cambiare quelle del regolatore
COPY requirements.txt requirements-emporia.txt requirements-riscaldamento.txt /tmp/
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
 && python -m venv /opt/venv-emporia \
 && /opt/venv-emporia/bin/pip install --no-cache-dir -r /tmp/requirements-emporia.txt \
 && python -m venv /opt/venv-riscaldamento \
 && /opt/venv-riscaldamento/bin/pip install --no-cache-dir -r /tmp/requirements-riscaldamento.txt \
 && rm /tmp/requirements*.txt

# I container girano come tressilloide (1000), che qui non ha una home:
# matplotlib tiene la sua cache in /tmp
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Rome \
    MPLCONFIGDIR=/tmp/matplotlib
