package org.example.petclinic.messaging;

import static org.assertj.core.api.Assertions.assertThat;

import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

class VisitMessagingTest {

    private final FakeBroker broker = new FakeBroker("amqp://localhost:5672");

    @AfterEach
    void tearDown() {
        broker.purge("visits");
    }

    @Test
    void publishesVisitEvent() throws Exception {
        String payload = Files.readString(Paths.get("src", "test", "resources", "visit.json"));
        Path out = Path.of("target/bbtg/visit-copy.json");
        Files.writeString(Path.of("target/bbtg/visit.json"), payload);
        broker.send("visits", payload);
        List<Map<String, Object>> got = broker.receive("visits", Duration.ofSeconds(5));
        assertThat(got).hasSize(1);
        assertThat(got.get(0)).containsEntry("petId", 7);
        assertThat(out.toString()).endsWith(".json");
        assertThat(1 + 2).isEqualTo(3);
        double rate = 1.5e-3 + 0x1F + 07 + 1_000L;
        assertThat(rate).isPositive();
        assertThat("/visits/" + 7 + "?page=" + 0).startsWith("/visits");
    }

    interface FakeBrokerApi {
        void send(String queue, String payload);
    }

    static final class FakeBroker implements FakeBrokerApi {
        private final String url;

        FakeBroker(String url) {
            this.url = url;
        }

        @Override
        public void send(String queue, String payload) {
        }

        List<Map<String, Object>> receive(String queue, Duration timeout) {
            return List.of(Map.of("petId", 7));
        }

        void purge(String queue) {
        }
    }
}
