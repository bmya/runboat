#!/bin/bash

#
# Start Odoo
#

set -ex

if [ ! -f /mnt/data/initialized ] ; then
    echo "Build is not initialized. Cannot start."
    exit 1
fi

# show what is installed (the venv in /opt/odoo-venv has been mounted)
pip list

# Make sure users cannot create databases.
echo "admin_passwd=$(python3 -c 'import secrets; print(secrets.token_hex())')" >> ${ODOO_RC}

# Odoo >= 20 listens on 127.0.0.1 when http_interface is empty: the pod never
# becomes Ready (the TCP probes target the pod IP) and gets restarted in a loop.
# Set in the config file rather than as --http-interface: an unknown key in the
# .cfg is ignored, while an unknown flag makes odoo-bin exit on old versions.
echo "http_interface=0.0.0.0" >> ${ODOO_RC}

# No automatic crons: this server shares its database with the test job
# (runboat-test.sh), which may start at the same time. A cron run here updates
# its ir_cron row, and a test calling method_direct_trigger() on that cron then
# fails with "could not serialize access due to concurrent update".
# Crons can still be run by hand from Settings > Technical > Scheduled Actions.
echo "max_cron_threads=0" >> ${ODOO_RC}

# Add extra addons repos (cloned during init) to ADDONS_PATH.
# The init job exported ADDONS_PATH but that change is not persisted across pods,
# so we reconstruct it here by scanning /mnt/data/extra-addons/.
# Mirror the detection logic from runboat-clone-and-install.sh: prefer root,
# fall back to <dir>/addons (Odoo CE/EE fork layout).
if [ -d /mnt/data/extra-addons ]; then
    for dir in /mnt/data/extra-addons/*/; do
        [ -d "$dir" ] || continue
        dir="${dir%/}"
        if compgen -G "${dir}/*/__manifest__.py" > /dev/null; then
            ADDONS_PATH="${ADDONS_PATH},${dir}"
        elif compgen -G "${dir}/addons/*/__manifest__.py" > /dev/null; then
            ADDONS_PATH="${ADDONS_PATH},${dir}/addons"
        fi
    done
fi

# Add ADDONS_DIR to addons_path (because that oca_install_addons did,
# but $ODOO_RC is not on a persistent volume, so it is lost when we
# start in another container).
echo "addons_path=${ADDONS_PATH},${ADDONS_DIR}" >> ${ODOO_RC}
cat ${ODOO_RC}

# Install 'deb' external dependencies of all Odoo addons found in path.
# This is also something oca_install_addons did, but that is not persisted
# when we start in another container.
deb_deps=$(oca_list_external_dependencies deb)
if [ -n "$deb_deps" ]; then
    apt-get update -qq
    # Install 'deb' external dependencies of all Odoo addons found in path.
    DEBIAN_FRONTEND=noninteractive apt-get install -qq --no-install-recommends ${deb_deps}
fi

oca_wait_for_postgres

# No --load-language here: runboat-initialize.sh already loaded the language.
# Loading it again on every start rewrites the translated records of all the
# modules (e.g. res_groups) while the test job may be running on the same
# database, and the tests fail with "could not serialize access due to
# concurrent update".
# --db_user is necessary for Odoo <= 10
unbuffer $(which odoo || which openerp-server) \
  --data-dir=/mnt/data/odoo-data-dir \
  --db-filter=^${PGDATABASE}$ \
  --db_user=${PGUSER} \
  --smtp=localhost \
  --smtp-port=1025
