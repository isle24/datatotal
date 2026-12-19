#!/bin/sh

resolve_go_collector_port() {
  app_port="${APP_PORT:-8088}"
  collector_port="${GO_COLLECTOR_PORT:-18088}"

  if [ "$collector_port" = "$app_port" ]; then
    collector_port=$((collector_port + 1))
  fi

  printf '%s\n' "$collector_port"
}

# Match the values accepted by the Python service. An explicit disabled
# capture setting must also prevent the separate libpcap process from starting.
collector_option() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]'
}

go_capture_enabled() {
  for setting in "${ENABLE_PACKET_CAPTURE-true}" "${GO_COLLECTOR_ENABLED-true}"; do
    case "$(collector_option "$setting")" in
      1|true|yes|on) ;;
      *) return 1 ;;
    esac
  done
  case "$(collector_option "${COLLECTOR_MODE-auto}")" in
    off|python) return 1 ;;
  esac
  [ "$(collector_option "${COLLECTOR_PROFILE-balanced}")" != "low" ]
}
