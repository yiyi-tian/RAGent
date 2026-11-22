#include "client/status.h"
#include <assert.h>
#include <string.h>

static void record(ClientStatus *status, const char *json)
{
    Frame frame = {
        .type = MESSAGE_RESPONSE,
        .body = (unsigned char *)json,
        .body_length = strlen(json),
    };
    client_status_record(status, &frame);
}

int main(void)
{
    ClientStatus first;
    ClientStatus second;
    assert(client_status_init(&first) == 0);
    assert(client_status_init(&second) == 0);
    assert(strncmp(first.session_id, "ragent-", 7) == 0);
    assert(strcmp(first.session_id, second.session_id) != 0);
    Frame configuration = {
        .type = MESSAGE_SESSION_READY,
        .body = (unsigned char *)"{\"model_info\":{\"model\":\"test-model\","
            "\"context_window_tokens\":128000}}",
    };
    configuration.body_length = strlen((char *)configuration.body);
    client_status_configure(&first, &configuration);
    assert(strcmp(first.model, "test-model") == 0);
    assert(first.context_window == 128000 && first.last_input_known);
    assert(first.last_input_tokens == 0 && first.input_tokens == 0);
    assert(first.output_tokens == 0 && first.usage_complete);
    const char *known = "{\"telemetry\":{\"model\":\"test-model\","
        "\"context_window_tokens\":128000,\"calls\":1,\"input_tokens\":1240,"
        "\"output_tokens\":856,\"complete\":true,\"last_input_tokens\":1240}}";
    record(&first, known);
    record(&first, known);
    assert(first.input_tokens == 2480 && first.output_tokens == 1712);
    assert(first.usage_complete && first.last_input_known);
    assert(first.last_input_tokens == 1240 && first.context_window == 128000);
    client_status_configure(&first, &configuration);
    assert(first.last_input_tokens == 1240 && first.input_tokens == 2480);
    record(&first, "{\"telemetry\":false}");
    assert(!first.usage_complete && !first.last_input_known);
    assert(first.input_tokens == 2480);
    record(&first, known);
    assert(first.last_input_known && !first.usage_complete);
    record(&first, "{}");
    assert(!first.last_input_known);
    record(&second, "{\"telemetry\":{\"model\":\"m\",\"calls\":1,"
        "\"context_window_tokens\":0,\"input_tokens\":-1,\"output_tokens\":0,"
        "\"complete\":true,\"last_input_tokens\":0}}");
    assert(second.input_tokens == 0 && !second.usage_complete);
    return 0;
}
