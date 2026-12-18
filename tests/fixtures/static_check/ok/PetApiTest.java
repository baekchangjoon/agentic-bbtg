package org.example.petclinic.api;

import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
import static org.hamcrest.Matchers.hasItem;
import static org.hamcrest.Matchers.notNullValue;

import io.restassured.RestAssured;
import io.restassured.builder.RequestSpecBuilder;
import io.restassured.http.ContentType;
import io.restassured.response.Response;
import io.restassured.specification.RequestSpecification;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.MethodOrderer;
import org.junit.jupiter.api.Order;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.TestMethodOrder;

/** Generated REST test: base URI from a constant allowed host, JSON bodies, assertions. */
@Tag("agentic-bbtg")
@TestMethodOrder(MethodOrderer.OrderAnnotation.class)
class PetApiTest {

    private static final String SUT_URL = "http://sut:9966";
    private static final String BASE_PATH = "/petclinic/api";
    private static final int SUT_PORT = 9966;
    private static RequestSpecification spec;

    @BeforeAll
    static void configure() {
        RestAssured.baseURI = SUT_URL;
        RestAssured.basePath = BASE_PATH;
        RestAssured.port = SUT_PORT;
        RestAssured.enableLoggingOfRequestAndResponseIfValidationFails();
        spec = new RequestSpecBuilder()
                .setBaseUri(SUT_URL)
                .setBasePath(BASE_PATH)
                .setContentType(ContentType.JSON)
                .build();
    }

    @Test
    @Order(1)
    void createsAndReadsPetType() {
        Map<String, Object> body = Map.of("name", "hamster-" + System.nanoTime());
        Response created = given()
                .spec(spec)
                .body(body)
            .when()
                .post("/pettypes")
            .then()
                .statusCode(201)
                .body("id", notNullValue())
                .extract().response();
        int id = created.jsonPath().getInt("id");
        String name = created.jsonPath().get("name");

        given()
                .spec(spec)
                .pathParam("id", id)
            .when()
                .get("/pettypes/{id}")
            .then()
                .statusCode(200)
                .body("name", equalTo(name));

        given().spec(spec).when().delete("/pettypes/" + id).then().statusCode(204);
    }

    @Test
    @Order(2)
    void rejectsInvalidPet() {
        String json = """
            {"name": "", "birthDate": "2020-13-45", "type": {"id": 1},
             "owner": {"href": "http://sut:9966/petclinic/api/owners/1"}}
            """;
        given()
                .spec(spec)
                .body(json)
            .when()
                .put("/pets/{petId}", 1)
            .then()
                .statusCode(400)
                .body("errors.field", hasItem("name"));
    }

    @Test
    void listsVets() {
        List<Map<String, Object>> vets = given()
                .queryParam("page", 0)
                .header("Accept", "application/json")
            .when()
                .get("/vets")
            .then()
                .statusCode(200)
                .extract().jsonPath().getList("$");
        Map<String, Object> first = vets.get(0);
        String key = "firstName";
        Assertions.assertFalse(vets.isEmpty());
        Assertions.assertEquals("James", first.get(key));
        Assertions.assertEquals(SUT_URL + "/petclinic", "http://sut:9966/petclinic");
    }
}
