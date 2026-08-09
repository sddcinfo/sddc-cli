{{- define "repo-wiki.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "repo-wiki.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "repo-wiki.labels" -}}
helm.sh/chart: {{ include "repo-wiki.chart" . }}
app.kubernetes.io/name: {{ include "repo-wiki.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "repo-wiki.selectorLabels" -}}
app.kubernetes.io/name: {{ include "repo-wiki.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}
