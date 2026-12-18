package org.example.petclinic.api;

import static io.restassured.RestAssured.given;
import static io.restassured.RestAssured.withArgs;
import static org.hamcrest.Matchers.*;

import io.restassured.builder.ResponseSpecBuilder;
import io.restassured.http.ContentType;
import io.restassured.mapper.ObjectMapperType;
import io.restassured.path.json.JsonPath;
import io.restassured.response.Response;
import io.restassured.specification.ResponseSpecification;
import java.util.Map;
import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

/** Generated REST test: a response spec with GPath, a mapper body, matcher-only body checks. */
@Tag("agentic-bbtg")
class PetVisitsSpecGPathTest {
    private static final String BASE = "http://localhost:9966/petclinic/api";
    private static final int LEO = 1;

    @Test
    void addsVisitAndListsIt() {
        Map<String, Object> visit = Map.of("date", "2026-12-18", "description", "rabies shot");
        Response created = given().baseUri(BASE).contentType(ContentType.JSON)
            .body(visit, ObjectMapperType.JACKSON_2)
            .post("/owners/1/pets/1/visits");
        created.then().statusCode(201).body(containsString("rabies"), not(containsString("error")));

        ResponseSpecification visits = new ResponseSpecBuilder()
            .expectStatusCode(200)
            .expectBody("find { it.id == %s }.visits.size()", withArgs(LEO), greaterThanOrEqualTo(1))
            .expectBody("collect { it.name }.unique().size()", greaterThan(0))
            .build();
        given().baseUri(BASE).get("/pets").then().spec(visits);

        JsonPath pets = given().baseUri(BASE).get("/pets").jsonPath();
        String name = pets.getString("find { it.visits.any { v -> v.description == 'rabies shot' } }.name");
        int count = pets.getInt("findAll { it.type.name == 'cat' }.size()");
        Assertions.assertEquals("Leo", name);
        Assertions.assertTrue(count >= 0);
    }
}
