package org.example.petclinic.api;

import static io.restassured.RestAssured.given;
import static io.restassured.RestAssured.withArgs;
import static org.hamcrest.Matchers.*;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.restassured.RestAssured;
import io.restassured.http.ContentType;
import java.util.List;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

/** Generated REST test: GPath closures (find/findAll) and withArgs templates over the owner list. */
@Tag("agentic-bbtg")
class OwnerSearchGPathTest {
    private static final String OWNER_BY_ID = "find { it.id == %s }";
    private static final int GEORGE = 1;

    @BeforeAll
    static void base() {
        RestAssured.baseURI = "http://sut";
        RestAssured.port = 9966;
    }

    @Test
    void findsOwnersByCityAndName() {
        given().accept(ContentType.JSON)
            .when().get("/petclinic/api/owners")
            .then().statusCode(200)
            .body("findAll { it.city == 'Madison' }.lastName", hasItems("Franklin"))
            .body("find { it.lastName == 'Davis' && it.city != null }.city", equalTo("Sun Prairie"))
            .body("findAll { it.lastName =~ /^D/ }.size()", greaterThanOrEqualTo(1))
            .body("findAll { it.pets.size() > 0 }*.id", everyItem(greaterThan(0)))
            .body("find { it.id == %s }.firstName", withArgs(GEORGE), equalTo("George"))
            .body("find { it.lastName == '%s' }.telephone", withArgs("Davis"), notNullValue(),
                  "find { it.id == %s }.pets.name.flatten()", withArgs(2), hasItem("Basil"));
    }

    @Test
    void readsOneOwnerThroughRootPath() {
        given().get("/petclinic/api/owners")
            .then().rootPath(OWNER_BY_ID)
            .body("lastName", withArgs(GEORGE), equalTo("Franklin"))
            .body(withArgs(3), hasEntry("lastName", "Rodriquez"));
        List<Integer> withPets = given().get("/petclinic/api/owners")
            .jsonPath().getList("findAll { it.pets.size() > 0 }.id", Integer.class);
        Integer betty = given().get("/petclinic/api/owners")
            .then().extract().path("find { it.firstName == '%s' }.id", "Betty");
        assertTrue(withPets.contains(betty));
    }
}
