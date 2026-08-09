{{- define "imagegen.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "imagegen.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "imagegen.labels" -}}
helm.sh/chart: {{ include "imagegen.chart" . }}
app.kubernetes.io/name: {{ include "imagegen.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "imagegen.selectorLabels" -}}
app.kubernetes.io/name: {{ include "imagegen.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* image ref: prefer an immutable digest pin, else repository:tag */}}
{{- define "imagegen.image" -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ .Values.image.tag }}
{{- end -}}
{{- end }}
