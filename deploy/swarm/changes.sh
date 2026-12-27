#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# "Was ist neu" for deploy/swarm/update.sh and deploy/compose/update.sh (source this file).
# Template: Todolino deploy/swarm/changes.sh (same path). Deviation: reads the labels of the already pulled local
# image instead of a registry config, because Compose shares this file and no second registry call is needed.
#
# The CI writes the change list of an image build (scripts/image-changes.sh --label: gzip + base64) into the image
# label below. Both update scripts have the new image on the machine before they change anything (Swarm:
# resolve_image pulled it, Compose: `compose pull`), so the list is read from the local image: no registry call, no
# token, nothing to stub. The running revision comes from the revision label of the running image.
#
# A missing list never stops an update: show_whats_new prints a hint and returns 0.
changes_label=org.thermoctl-fleet.changes
revision_label=org.opencontainers.image.revision
changes_show_max=${CHANGES_SHOW_MAX:-40}

# Value of one label of a local image (empty when the image or the label is missing).
image_label() {
  local value
  value=$(docker image inspect --format "{{index .Config.Labels \"$2\"}}" "$1" 2>/dev/null) || value=
  [[ "$value" != '<no value>' ]] || value=
  printf '%s' "$value"
}

# Unpacks a label value; fails when it is empty or not a change list.
changes_decode() {
  local text
  [[ -n "$1" ]] || return 1
  text=$(printf '%s' "$1" | base64 -d 2>/dev/null | gzip -dc 2>/dev/null) || return 1
  [[ "$text" == '# '* ]] || return 1
  printf '%s\n' "$text"
}

# print_changes LIST REVISION: the bullets of all commits after REVISION, newest first, at most $changes_show_max.
print_changes() {
  printf '%s\n' "$1" | awk -v cur="$2" -v max="$changes_show_max" '
    function hit(s) { return cur != "" && index(s, cur) == 1 }
    /^## [0-9a-f]+ / { if (hit($2)) { found = 1; exit } sha = substr($2, 1, 7); next }
    /^<!-- skip [0-9a-f]+ -->/ { if (hit($3)) { found = 1; exit } next }
    /^- / { total++; if (total <= max) line[total] = "  " $0 " (" sha ")"; next }
    END {
      if (cur == "") print "  Laufende Revision unbekannt; hier die neuesten Einträge der Liste:"
      else if (!found) print "  Laufende Revision " substr(cur, 1, 7) " steht nicht in der Liste (älter als die Liste oder neuer als dieses Image); hier die neuesten Einträge:"
      if (total == 0) { print "  - keine für Nutzer sichtbaren Änderungen (nur Tests, CI oder Doku)"; exit }
      for (i = 1; i <= total && i <= max; i++) print line[i]
      if (total > max) print "  - … und " (total - max) " weitere"
    }'
}

# show_whats_new NEW_IMAGE [RUNNING_IMAGE [RUNNING_REVISION]]
# RUNNING_REVISION is for Compose: it reads it from the container before the pull.
# A rollback is told apart by the running image's own list: it contains the revision of the new image.
show_whats_new() {
  local new=$1 running=${2-} revision=${3-} list new_revision
  [[ -z "$running" || "$running" != "$new" ]] || return 0
  [[ -n "$revision" || -z "$running" ]] || revision=$(image_label "$running" "$revision_label")
  new_revision=$(image_label "$new" "$revision_label")
  [[ -z "$revision" || "$revision" != "$new_revision" ]] || return 0
  if [[ -n "$running" && -n "$new_revision" ]] &&
    list=$(changes_decode "$(image_label "$running" "$changes_label")") &&
    grep -Eq "^(## |<!-- skip )$new_revision" <<< "$list"; then
    echo "Zurück auf eine ältere Version (${new_revision:0:7}). Diese Änderungen entfallen:"
    print_changes "$list" "$new_revision"
    echo
    return 0
  fi
  if ! list=$(changes_decode "$(image_label "$new" "$changes_label")"); then
    echo "Was ist neu: keine Änderungsliste im Image $new (das Update geht trotzdem weiter)."
    return 0
  fi
  echo 'Was ist neu:'
  print_changes "$list" "$revision"
  echo
}
