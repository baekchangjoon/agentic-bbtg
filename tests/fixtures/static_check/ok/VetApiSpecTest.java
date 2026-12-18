package org.example.petclinic.api;

import static io.restassured.RestAssured.given;
import static io.restassured.RestAssured.when;
import static org.hamcrest.Matchers.*;
import static org.junit.jupiter.api.Assertions.assertAll;
import static org.junit.jupiter.api.Assertions.assertEquals;

import io.restassured.builder.RequestSpecBuilder;
import io.restassured.builder.ResponseSpecBuilder;
import io.restassured.filter.log.LogDetail;
import io.restassured.http.ContentType;
import io.restassured.specification.RequestSpecification;
import io.restassured.specification.ResponseSpecification;
import java.time.Duration;
import java.util.Map;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.Timeout;

@Tag("agentic-bbtg")
class VetApiSpecTest {
    private static final String BASE = "http://localhost:9966/petclinic/api";
    private static RequestSpecification req;
    private static ResponseSpecification ok;

    @BeforeAll
    static void specs() {
        req = new RequestSpecBuilder().setBaseUri(BASE).setContentType(ContentType.JSON)
            .addHeader("X-Test-Run", "bbtg").log(LogDetail.URI).build();
        ok = new ResponseSpecBuilder().expectStatusCode(200).expectContentType(ContentType.JSON)
            .expectResponseTime(lessThan(5L), TimeUnit.SECONDS).build();
    }

    @Test
    @Timeout(10)
    void listsVetsWithSpecialties() {
        given(req).when().get("/vets").then().spec(ok)
            .body("size()", greaterThanOrEqualTo(1))
            .body("specialties.flatten().name", hasItem("radiology"))
            .body("find { it.lastName == 'Carter' }.specialties", empty());
    }

    @Test
    void updatesSpecialty() {
        Map<String, Object> body = Map.of("id", 1, "name", "radiology");
        var resp = given(req).body(body).put("/specialties/{id}", 1);
        assertAll(
            () -> assertEquals(204, resp.statusCode()),
            () -> assertEquals("", resp.asString()));
        when().get(BASE + "/specialties/1").then().body("name", equalTo("radiology"))
            .time(lessThan(Duration.ofSeconds(3).toMillis()));
    }
}
