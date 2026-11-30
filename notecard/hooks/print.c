/**
 * Copyright (c) 2025 Blues Inc.
 *
 * MIT License. Use of this source code is governed by licenses granted
 * by the copyright holder including that found in the LICENSE file.
 */

#include <string.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

LOG_MODULE_REGISTER(note_debug);

#if defined(CONFIG_BLUES_NOTECARD_LOGGING)

/* note-c emits each log line in pieces ("[INFO] ", the message, then "\r\n"),
 * so collect them into one line and log it once the newline arrives. Longer
 * lines are truncated rather than left for the logger to drop.
 */
#define NOTE_DEBUG_LINE_MAX 512

static char line[NOTE_DEBUG_LINE_MAX];
static size_t line_len;
static bool truncated;
static K_MUTEX_DEFINE(line_mutex);

static bool strip_prefix(const char **msg, const char *prefix)
{
	size_t n = strlen(prefix);

	if (strncmp(*msg, prefix, n) == 0) {
		*msg += n;
		return true;
	}
	return false;
}

/* Log the buffered line at the Zephyr level matching note-c's prefix. */
static void flush_line(void)
{
	const char *msg = line;
	const char *more = truncated ? " ...(truncated)" : "";

	if (line_len == 0) {
		return;
	}
	line[line_len] = '\0';

	if (strip_prefix(&msg, "[ERROR] ")) {
		LOG_ERR("%s%s", msg, more);
	} else if (strip_prefix(&msg, "[WARN] ")) {
		LOG_WRN("%s%s", msg, more);
	} else if (strip_prefix(&msg, "[DEBUG] ")) {
		LOG_DBG("%s%s", msg, more);
	} else {
		(void)strip_prefix(&msg, "[INFO] ");
		LOG_INF("%s%s", msg, more);
	}
	line_len = 0;
	truncated = false;
}

size_t note_debug_print(const char *text)
{
	if (text == NULL) {
		return 0;
	}

	k_mutex_lock(&line_mutex, K_FOREVER);
	for (const char *p = text; *p != '\0'; p++) {
		if (*p == '\n') {
			flush_line();
		} else if (*p == '\r') {
			continue;
		} else if (line_len < sizeof(line) - 1) {
			line[line_len++] = *p;
		} else {
			truncated = true;
		}
	}
	k_mutex_unlock(&line_mutex);

	return 1;
}

#else

size_t note_debug_print(const char *text)
{
	ARG_UNUSED(text);
	return 0;
}

#endif
