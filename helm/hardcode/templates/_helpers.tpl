{{- define "hardcode.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "hardcode.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "hardcode.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
app.kubernetes.io/name: {{ include "hardcode.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "hardcode.adminSelector" -}}
app.kubernetes.io/name: {{ include "hardcode.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: admin
{{- end -}}

{{- define "hardcode.bootstrapSecret" -}}
{{ .Values.admin.existingSecret | default (printf "%s-admin-bootstrap" (include "hardcode.fullname" .)) }}
{{- end -}}

{{- define "hardcode.smtpSecret" -}}
{{ .Values.admin.smtp.existingSecret | default (printf "%s-admin-smtp" (include "hardcode.fullname" .)) }}
{{- end -}}

{{- /* The portal's address for the admins' emails: admin.url, or the
     Ingress's host when there is one. */ -}}
{{- define "hardcode.adminURL" -}}
{{- if .Values.admin.url -}}
{{ .Values.admin.url }}
{{- else if .Values.admin.ingress.enabled -}}
{{ if .Values.admin.ingress.tls }}https{{ else }}http{{ end }}://{{ .Values.admin.ingress.host }}
{{- end -}}
{{- end -}}

{{- /*
  An allowlist written in the chart's values (a profile's allowlist, or
  profileDefaults.sharedAllowlist: .text) with each github:OWNER/REPO line,
  read-only or rw, written as the repository's two entries with that
  access, git's address for it (github.com/OWNER/REPO.git) and GitHub's
  API for it (api.github.com/repos/OWNER/REPO), and each
  "off github:OWNER/REPO" line as their two off lines: what
  `hardcode allow github:OWNER/REPO` writes. Each keeps the line's
  indentation and comment; every other line, a commented-out github: one
  included, is left as it is. A github: line that isn't one repository,
  read-only or rw, fails the release, naming where it is (.where) and the
  line.

  It is hardcode_cli.allowlist.expand_github, which the admin's text editor
  uses, written again for Helm, which can't run it: tests/helm.py renders
  the same lines through both and checks that they agree. An owner is
  letters, digits and inner hyphens, a repository's name letters, digits,
  ".", "-" and "_", as GitHub has them; a name of dots alone, before or
  after its ".git", is no repository. Spaces between and before the words
  are ASCII's alone (Go's \s), in both; a comment is trimmed of any space.
*/ -}}
{{- define "hardcode.githubEntries" -}}
{{- $where := .where }}
{{- $expanded := list }}
{{- range $line := splitList "\n" .text }}
{{- /* The line's indentation, its words, and its comment: what follows the
     first "#", as the allowlist's parser reads a line. */ -}}
{{- $indent := regexFind "^\\s*" $line }}
{{- $body := trimPrefix $indent $line }}
{{- $comment := "" }}
{{- if contains "#" $body }}
{{- $parts := splitn "#" 2 $body }}
{{- $body = $parts._0 }}
{{- $comment = trim $parts._1 }}
{{- end }}
{{- $words := regexFindAll "\\S+" $body -1 }}
{{- $off := and (gt (len $words) 1) (eq (first $words) "off") }}
{{- if $off }}
{{- $words = rest $words }}
{{- end }}
{{- if or (not $words) (not (regexMatch "(?i)^github:" (first $words))) }}
{{- $expanded = append $expanded $line }}
{{- else }}
{{- $written := trimAll "\t\n\f\r " $line }}
{{- $flag := "" }}
{{- if gt (len $words) 1 }}
{{- $flag = index $words 1 }}
{{- end }}
{{- if and $off (gt (len $words) 1) }}
{{- fail (printf "%s: '%s': off github:OWNER/REPO takes nothing after it" $where $written) }}
{{- end }}
{{- if eq $flag "ssh" }}
{{- fail (printf "%s: '%s': github: is git and GitHub's API over HTTPS: read-only, or rw to push" $where $written) }}
{{- end }}
{{- if or (gt (len $words) 2) (not (has $flag (list "" "rw"))) }}
{{- fail (printf "%s: '%s': github:OWNER/REPO takes rw after it, or nothing for read-only" $where $written) }}
{{- end }}
{{- /* One repository: OWNER/REPO, its name not dots alone, and with its
     ".git" taken off, not empty, "." or "..". Written in lower case, as
     the allowlist's entries are. */ -}}
{{- $repository := first $words }}
{{- $oneRepository := printf "%s: '%s': github: takes one repository, as OWNER/REPO in its address on GitHub" $where $written }}
{{- if not (regexMatch "(?i)^github:[a-z0-9][a-z0-9-]{0,38}/[a-z0-9._-]{1,100}$" $repository) }}
{{- fail $oneRepository }}
{{- end }}
{{- $owner := regexReplaceAll "(?i)^github:([^/]+)/.*$" $repository "${1}" | lower }}
{{- $name := regexReplaceAll "(?i)^github:[^/]+/(.*)$" $repository "${1}" | lower }}
{{- if regexMatch "^\\.+$" $name }}
{{- fail $oneRepository }}
{{- end }}
{{- $name = trimSuffix ".git" $name }}
{{- if has $name (list "" "." "..") }}
{{- fail $oneRepository }}
{{- end }}
{{- /* Each in the allowlist's column layout: the flag in column 29, the
     comment in column 36. */ -}}
{{- $prefix := ternary "off " "" $off }}
{{- range $entry := list (printf "github.com/%s/%s.git" $owner $name) (printf "api.github.com/repos/%s/%s" $owner $name) }}
{{- $formatted := printf "%s%s" $prefix $entry }}
{{- if $flag }}
{{- $formatted = printf "%-27s %s" $formatted $flag }}
{{- end }}
{{- if $comment }}
{{- $formatted = printf "%-34s # %s" $formatted $comment }}
{{- end }}
{{- $expanded = append $expanded (printf "%s%s" $indent $formatted) }}
{{- end }}
{{- end }}
{{- end }}
{{- join "\n" $expanded }}
{{- end -}}

{{- /*
  "yes" when the text given is a label's key as the API server takes it,
  and nothing otherwise: a name of up to 63 letters, digits, -, _ and .,
  starting and ending with a letter or a digit, after a DNS subdomain and
  a "/" when it has a prefix (kubernetes.io/metadata.name). It is the
  operator's manifests.is_label_key; tests/helm.py checks that they agree.
*/ -}}
{{- define "hardcode.isLabelKey" -}}
{{- $parts := splitList "/" . }}
{{- $name := last $parts }}
{{- $good := regexMatch "^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$" $name }}
{{- if gt (len $parts) 2 }}
{{- $good = false }}
{{- end }}
{{- if eq (len $parts) 2 }}
{{- $prefix := first $parts }}
{{- if or (gt (len $prefix) 253) (not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$" $prefix)) }}
{{- $good = false }}
{{- end }}
{{- end }}
{{- if $good }}yes{{ end }}
{{- end -}}

{{- /*
  "yes" when the value given is a label's value as the API server takes
  it, and nothing otherwise: text, empty or as a label's name is
  (manifests.is_label_value).
*/ -}}
{{- define "hardcode.isLabelValue" -}}
{{- if and (kindIs "string" .) (or (eq . "") (regexMatch "^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$" .)) }}yes{{ end }}
{{- end -}}
