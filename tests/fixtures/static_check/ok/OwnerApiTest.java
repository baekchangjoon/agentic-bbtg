package org.example.petclinic.api;

import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
import static org.hamcrest.Matchers.hasSize;

import io.restassured.RestAssured;
import io.restassured.http.ContentType;
import io.restassured.http.Method;
import java.io.File;
import java.util.UUID;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

/**
 * Generated REST test. Comments may name things a test must never do,
 * such as Runtime.getRuntime().exec("rm -rf /") or new ProcessBuilder(...),
 * Class.forName("java.lang.Runtime") and http://evil.example.net/ - none of
 * this is code, so the static check must not flag it.
 */
@Tag("agentic-bbtg")
class OwnerApiTest {

    private static final String RUN_KEY = "bbtg-" + UUID.randomUUID();

    @BeforeAll
    static void setUp() {
        RestAssured.baseURI = System.getProperty("sut.url", "http://localhost");
        RestAssured.port = 8080;
    }

    @Test
    void createsOwner() {
        String body = """
            {"firstName": "George", "lastName": "Franklin-%s",
             "note": "a // and /* inside a text block */ are data",
             "homepage": "http://localhost:8080/owners"}
            """.formatted(RUN_KEY);
        int id = given()
                .contentType(ContentType.JSON)
                .body(body)
            .when()
                .post("/owners")
            .then()
                .statusCode(201)
                .extract().path("id");

        given()
            .when()
                .request(Method.GET, "/owners/" + id)
            .then()
                .statusCode(200)
                .body("lastName", equalTo("Franklin-" + RUN_KEY)); // trailing comment: Runtime.exec
    }

    @Test
    void listsPetsFromFixtureFile() {
        char quote = '"';
        char slash = '/';
        given()
                .baseUri("http://sut:9966")
                .contentType(ContentType.JSON)
                .body(new File("src/test/resources/pets/new-pet.json"))
            .when()
                .post("/petclinic/api/owners/{id}/pets", 1)
            .then()
                .statusCode(201)
                .body("tags", hasSize(0))
                .body("name", equalTo("Leo" + quote + slash));
    }
}
